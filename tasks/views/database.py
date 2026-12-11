import hashlib
from datetime import datetime, timedelta
from pathlib import Path

from django import forms
from django.contrib import messages
from django.core import signing
from django.db import DatabaseError, connection, transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from ..models import (
    ACPUsageSnapshot, AgentLinkProposal, AgentQuestion, AgentRun, Approval,
    ArchitectCheck, ArchitectCheckDecision, DeferredTask, GateDecision,
    PermissionRequest, RepositorySettings, RunEvent, Task, TaskLinkEvent,
)


class CleanupForm(forms.Form):
    days = forms.IntegerField(label="Minimum age in days", min_value=1, max_value=36500, initial=10)


def _file_size(path):
    try:
        return {"size": path.stat().st_size}
    except FileNotFoundError:
        return {"missing": True}
    except OSError as error:
        return {"error": str(error)}


def _database_details():
    if connection.vendor != "sqlite":
        return {"error": "Database maintenance is available only for SQLite."}
    with connection.cursor() as cursor:
        values = {}
        for pragma in ("page_size", "page_count", "freelist_count", "journal_mode", "auto_vacuum"):
            cursor.execute(f"PRAGMA {pragma}")
            values[pragma] = cursor.fetchone()[0]
        cursor.execute("SELECT sqlite_version()")
        values["version"] = cursor.fetchone()[0]
    name = str(connection.settings_dict["NAME"])
    details = {
        "name": name,
        "version": values["version"],
        "journal_mode": values["journal_mode"],
        "auto_vacuum": {0: "None", 1: "Full", 2: "Incremental"}.get(values["auto_vacuum"], "Unknown"),
        "page_size": values["page_size"],
        "page_count": values["page_count"],
        "free_pages": values["freelist_count"],
        "free_bytes": values["freelist_count"] * values["page_size"],
    }
    if name != ":memory:" and not name.startswith("file:"):
        details["files"] = [
            {"label": label, **_file_size(Path(name + suffix))}
            for label, suffix in (("Database", ""), ("WAL", "-wal"), ("Shared memory", "-shm"))
        ]
    return details


def _cleanup_querysets(cutoff):
    protected_tasks = AgentRun.objects.filter(
        status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED), task__isnull=False,
    ).values("task_id")
    latest_run = AgentRun.objects.filter(task_id=OuterRef("task_id")).order_by("-id").values("pk")[:1]
    runs = AgentRun.objects.filter(
        status__in=(AgentRun.Status.COMPLETED, AgentRun.Status.CANCELLED, AgentRun.Status.ACKNOWLEDGED),
        finished_at__lt=cutoff,
    ).exclude(task_id__in=protected_tasks).exclude(
        Q(architect_investigation__isnull=False)
        | Q(architect_checks__investigations__isnull=False)
        | Q(link_proposals__outcome=AgentLinkProposal.Outcome.PENDING)
        | Q(permissions__resolved=False)
        | Q(questions__outcome=AgentQuestion.Outcome.PENDING)
    ).exclude(
        Q(task__isnull=False) & ~Q(task__status=Task.Status.DONE)
        & ~Q(task__status=Task.Status.ABANDONED)
        & (Q(pk=Subquery(latest_run)) | Q(task_version=F("task__version"), work_cycle=F("task__work_cycle")))
    ).distinct()
    approvals = Approval.objects.filter(created_at__lt=cutoff).exclude(task_id__in=protected_tasks)
    gates = GateDecision.objects.filter(created_at__lt=cutoff).exclude(task_id__in=protected_tasks).exclude(
        ~Q(task__status=Task.Status.DONE) & ~Q(task__status=Task.Status.ABANDONED)
        & Q(task_version=F("task__version"), work_cycle=F("task__work_cycle"))
    )
    links = TaskLinkEvent.objects.filter(created_at__lt=cutoff)
    return runs, approvals, gates, links


def _cleanup_snapshot(cutoff):
    runs, approvals, gates, links = _cleanup_querysets(cutoff)
    checks = ArchitectCheck.objects.filter(run__in=runs)
    groups = (
        ("Runs", runs),
        ("Run events", RunEvent.objects.filter(run__in=runs)),
        ("Usage records", ACPUsageSnapshot.objects.filter(run__in=runs)),
        ("Permission requests", PermissionRequest.objects.filter(run__in=runs)),
        ("Questions", AgentQuestion.objects.filter(run__in=runs)),
        ("Link proposals", AgentLinkProposal.objects.filter(run__in=runs)),
        ("Architect checks", checks),
        ("Architect check decisions", ArchitectCheckDecision.objects.filter(proposal_check__in=checks)),
        ("Approval decisions", approvals),
        ("Gate decisions", gates),
        ("Link history events", links),
        ("Deferred task run references cleared", DeferredTask.objects.filter(source_run__in=runs)),
        ("Retained gate run references cleared", GateDecision.objects.filter(source_run__in=runs).exclude(pk__in=gates)),
    )
    digest = hashlib.sha256()
    counts = []
    for label, queryset in groups:
        digest.update((label + "\n").encode())
        count = 0
        for pk in queryset.order_by("pk").values_list("pk", flat=True).iterator():
            digest.update(f"{pk}\n".encode())
            count += 1
        counts.append((label, count))
    return counts, digest.hexdigest()


def _error(request, message, status=400):
    return render(request, "tasks/error.html", {"message": message}, status=status)


@require_GET
def database_settings(request):
    try:
        details = _database_details()
    except DatabaseError as error:
        return _error(request, f"Could not inspect the database: {error}", 503)
    return render(request, "tasks/database.html", {"database": details, "cleanup_form": CleanupForm()})


@require_POST
def database_maintenance(request):
    if connection.vendor != "sqlite":
        return _error(request, "Database maintenance is available only for SQLite.")
    action = request.POST.get("action")
    if action in ("preview_optimize", "preview_compact"):
        return render(request, "tasks/database_confirm.html", {"operation": action.removeprefix("preview_")})
    if action in ("optimize", "compact"):
        try:
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA optimize" if action == "optimize" else "VACUUM")
        except DatabaseError as error:
            return _error(request, f"Database {action} failed: {error}", 409)
        messages.success(request, f"Database {action} completed.")
        return redirect("database_settings")
    if action == "preview_cleanup":
        form = CleanupForm(request.POST)
        if not form.is_valid():
            try:
                details = _database_details()
            except DatabaseError as error:
                return _error(request, f"Could not inspect the database: {error}", 503)
            return render(request, "tasks/database.html", {"database": details, "cleanup_form": form}, status=400)
        cutoff = timezone.now() - timedelta(days=form.cleaned_data["days"])
        try:
            counts, digest = _cleanup_snapshot(cutoff)
        except DatabaseError as error:
            return _error(request, f"Could not preview cleanup: {error}", 503)
        token = signing.dumps({"cutoff": cutoff.isoformat(), "digest": digest}, salt="database-cleanup")
        return render(request, "tasks/database_confirm.html", {
            "operation": "cleanup", "cutoff": cutoff, "counts": counts, "token": token,
        })
    if action == "cleanup":
        if request.POST.get("confirmation") != "DELETE":
            return _error(request, "Type DELETE to confirm cleanup.")
        try:
            payload = signing.loads(request.POST.get("token", ""), salt="database-cleanup", max_age=900)
            cutoff = datetime.fromisoformat(payload["cutoff"])
            expected_digest = payload["digest"]
        except (signing.BadSignature, KeyError, TypeError, ValueError):
            return _error(request, "Cleanup preview expired or is invalid. Preview it again.")
        try:
            with transaction.atomic():
                if not RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations")):
                    return _error(request, "Repository settings are unavailable.", 409)
                counts, digest = _cleanup_snapshot(cutoff)
                if digest != expected_digest:
                    return _error(request, "Eligible history changed since the preview. Preview it again.", 409)
                runs, approvals, gates, links = _cleanup_querysets(cutoff)
                approvals.delete()
                gates.delete()
                links.delete()
                runs.delete()
        except DatabaseError as error:
            return _error(request, f"Cleanup failed; no changes were saved: {error}", 409)
        messages.success(request, f"Cleanup completed: {counts[0][1]} runs and eligible history removed.")
        return redirect("database_settings")
    return _error(request, "Invalid database maintenance action.")
