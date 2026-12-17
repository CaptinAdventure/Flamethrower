import logging
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import OperationalError, connection, transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from ..db import is_sqlite_busy
from ..forms import ProjectToolingForm, StageForm, TaskAcpForm, TaskMetadataForm, TaskModelForm, ToolingDecisionForm
from ..models import AcpEndpoint, AgentRun, RepositorySettings, RunEvent, Task, ToolingProposal, WorkerPresence

logger = logging.getLogger(__name__)


def _render_project_settings(request, *, tooling_form=None, proposal_id=None, decision_form=None, status=200):
    if tooling_form is None:
        configuration, _ = RepositorySettings.objects.get_or_create(pk=1)
        tooling_form = ProjectToolingForm(instance=configuration)
    pending = ToolingProposal.objects.filter(outcome=ToolingProposal.Outcome.PENDING).select_related("source_run__task")
    page_number = request.GET.get("proposals_page")
    if proposal_id:
        page_number = (pending.filter(pk__lt=proposal_id).count() // 20) + 1
    proposals = Paginator(pending, 20).get_page(page_number)
    rows = [{
        "proposal": proposal,
        "form": decision_form if proposal.pk == proposal_id else ToolingDecisionForm(
            initial={"action": "approve", "entry": proposal.suggested_entry},
            auto_id=f"proposal_{proposal.pk}_%s",
        ),
    } for proposal in proposals]
    return render(request, "tasks/project_settings.html", {
        "tooling_form": tooling_form, "proposal_rows": rows, "tooling_proposals": proposals,
    }, status=status)


@require_http_methods(["GET", "POST"])
def project_settings(request):
    configuration, _ = RepositorySettings.objects.get_or_create(pk=1)
    form = ProjectToolingForm(request.POST if request.method == "POST" else None, instance=configuration)
    if request.method == "POST" and form.is_valid():
        form.save(commit=False).save(update_fields=["tooling"])
        messages.success(request, "Tooling saved for new ACP runs. Existing runs were not changed.")
        return redirect("project_settings")
    return _render_project_settings(request, tooling_form=form, status=400 if request.method == "POST" else 200)


@require_POST
@transaction.atomic
def decide_tooling(request, proposal_id):
    RepositorySettings.objects.get_or_create(pk=1)
    if connection.vendor == "sqlite":
        RepositorySettings.objects.filter(pk=1).update(tooling=F("tooling"))
    configuration = RepositorySettings.objects.select_for_update().get(pk=1)
    proposal = get_object_or_404(ToolingProposal.objects.select_for_update(), pk=proposal_id)
    if proposal.outcome != ToolingProposal.Outcome.PENDING:
        return render(request, "tasks/error.html", {"message": "This tooling proposal was already decided. Reload project settings."}, status=409)
    form = ToolingDecisionForm(request.POST, auto_id=f"proposal_{proposal.pk}_%s")
    if form.is_valid():
        if form.cleaned_data["action"] == "approve":
            entry = form.cleaned_data["entry"]
            guide = "\n\n".join(part for part in (configuration.tooling.rstrip(), entry) if part)
            if len(guide) > RepositorySettings._meta.get_field("tooling").max_length:
                form.add_error("entry", "The combined tooling guide exceeds 4000 characters. Shorten this entry or edit the guide first.")
            else:
                configuration.tooling = guide
                configuration.save(update_fields=["tooling"])
                proposal.reviewed_entry = entry
                proposal.outcome = ToolingProposal.Outcome.APPROVED
        else:
            proposal.outcome = ToolingProposal.Outcome.REJECTED
        if not form.errors:
            proposal.decided_at = timezone.now()
            proposal.save(update_fields=["outcome", "reviewed_entry", "decided_at"])
            messages.success(request, f"Tooling proposal {proposal.get_outcome_display().lower()}. Existing runs were not changed.")
            return redirect(reverse("project_settings") + "#tooling-proposals")
    return _render_project_settings(request, proposal_id=proposal.pk, decision_form=form, status=400)


def task_settings_context(task, *, metadata_form=None, acp_form=None, model_form=None):
    return {
        "settings_metadata_form": metadata_form if metadata_form is not None else TaskMetadataForm(
            task=task, initial={
                "status": task.status, "severity": task.severity,
                "blocked_reason": task.blocked_reason,
            }, auto_id="settings_%s",
        ),
        "settings_acp_form": acp_form if acp_form is not None else TaskAcpForm(instance=task, auto_id="acp_%s"),
        "ai_model_form": model_form if model_form is not None else TaskModelForm(task=task, auto_id="ai_%s"),
    }


@require_POST
def set_task_model(request, task_id):
    from .detail import task_detail

    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
        form = TaskModelForm(request.POST, task=task, auto_id="ai_%s")
        revision = StageForm(request.POST)
        status = 400
        if form.is_valid() and revision.is_valid():
            if task.is_stale(**revision.cleaned_data):
                form.add_error(None, "The task changed. Reload before changing its model.")
                status = 409
            else:
                endpoint_id, model_id = form.selections[form.cleaned_data["model"]]
                descendants = set()
                children = [task.pk]
                while children:
                    children = list(
                        Task.objects.filter(parent_id__in=children).exclude(pk__in=descendants | {task.pk})
                        .values_list("pk", flat=True)
                    )
                    descendants.update(children)
                propagation = form.cleaned_data["propagation"]
                if descendants and not propagation:
                    return render(request, "tasks/model_propagation.html", {
                        "task": task, "form": form, "revision": revision,
                        "child_count": len(descendants),
                    })
                targets = Task.objects.filter(pk=task.pk)
                if propagation == "all":
                    targets = Task.objects.filter(pk__in=descendants | {task.pk})
                elif propagation == "automatic":
                    targets = Task.objects.filter(Q(pk=task.pk) | Q(pk__in=descendants, model_id=""))
                targets.exclude(model_endpoint_id=endpoint_id, model_id=model_id).update(
                    model_endpoint_id=endpoint_id, model_id=model_id,
                    stage_version=F("stage_version") + 1, updated_at=timezone.now(),
                )
                messages.success(request, "Model preference saved for future runs. Existing runs were not restarted or changed.")
                return redirect(reverse("task_detail", args=[task.pk]) + "#ai-settings")
        elif not revision.is_valid():
            form.add_error(None, "Invalid task revision. Reload before changing its model.")
    response = task_detail(request, task_id, settings_forms={"model_form": form})
    response.status_code = status
    return response


@require_POST
def refresh_task_models(request, task_id):
    from flamethrower.rabbit_presence import discovery_available
    from flamethrower.rabbit_transport import WorkerUnavailableBeforeStart
    from ..acp import RESERVED_RUN_STATUSES, check_endpoint_connection, worker_capacity

    get_object_or_404(Task, pk=task_id)
    endpoints = list(AcpEndpoint.objects.filter(enabled=True).order_by("priority", "id"))
    if not endpoints:
        messages.error(request, "No enabled workers are configured. Add or enable an ACP first.")
    discovery = discovery_available()
    for endpoint in endpoints:
        presence = WorkerPresence.objects.filter(worker_id=endpoint.worker_id).first()
        _, reason = worker_capacity(endpoint, presence, discovery=discovery)
        if not reason and endpoint.runs.filter(status__in=RESERVED_RUN_STATUSES).exists():
            reason = "Finish active runs and acknowledge interruptions before refreshing this worker's models."
        if reason:
            messages.warning(request, f"{endpoint.name}: {reason}")
            continue
        try:
            check_endpoint_connection(endpoint)
        except WorkerUnavailableBeforeStart as error:
            messages.warning(request, f"{endpoint.name}: {error}")
        except Exception as error:
            logger.exception("Could not refresh models for ACP %s", endpoint.pk)
            messages.error(request, f"{endpoint.name}: Could not refresh models: {error}")
        else:
            endpoint.refresh_from_db(fields=["available_models"])
            if endpoint.available_models:
                messages.success(request, f"{endpoint.name}: Refreshed {len(endpoint.available_models)} model choices.")
            else:
                messages.warning(request, f"{endpoint.name}: The worker does not advertise selectable models.")
    return redirect(reverse("task_detail", args=[task_id]) + "#ai-settings")


@require_POST
def set_task_acp(request, task_id):
    from .detail import task_detail
    from .editing import persist_task_content

    task = get_object_or_404(Task, pk=task_id)
    form = TaskAcpForm(request.POST, instance=task, auto_id="acp_%s")
    revision = StageForm(request.POST)
    status = 400
    if form.is_valid() and revision.is_valid():
        original = get_object_or_404(Task, pk=task_id)
        if (
                not original.is_stale(**revision.cleaned_data)
                and persist_task_content(
            task_id, original, {key: getattr(original, key) for key in ("title", "request", "plan")},
            **revision.cleaned_data, acp_selection=form.cleaned_data["acp_selection"],
            selected_acp_endpoint=form.cleaned_data["selected_acp_endpoint"], update_acp=True,
        )
        ):
            messages.success(request, "ACP selection saved. The task's workflow state is unchanged.")
            return redirect(reverse("task_detail", args=[task.pk]) + "#settings")
        form.add_error(None,
                       "The task changed or has an active or interrupted run. Reload, finish or cancel active runs, and acknowledge interruptions before changing ACP selection.")
        status = 409
    elif not revision.is_valid():
        form.add_error(None, "Invalid task revision. Reload before changing ACP selection.")
    response = task_detail(request, task_id, settings_forms={"acp_form": form})
    response.status_code = status
    return response


@require_POST
def set_task_brave_mode(request, task_id):
    enabled = request.POST.get("enabled")
    previous = request.POST.get("previous")
    if enabled not in ("true", "false") or previous not in ("true", "false"):
        return render(request, "tasks/error.html", {"message": "Invalid Brave Mode setting."}, status=400)
    if enabled == "true" and request.POST.get("confirmed") != "true":
        return render(request, "tasks/error.html", {"message": "Confirm before enabling Brave Mode."}, status=400)
    try:
        with transaction.atomic():
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=task_id).update(brave_mode=F("brave_mode"))
            task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
            if task.brave_mode != (previous == "true"):
                return render(request, "tasks/error.html", {
                    "message": "Brave Mode changed. Reload the task before trying again.",
                }, status=409)
            ids = [task.pk]
            seen = set(ids)
            frontier = ids[:]
            while frontier:
                children = list(Task.objects.select_for_update().filter(parent_id__in=frontier).order_by("pk"))
                frontier = [child.pk for child in children if child.pk not in seen]
                seen.update(frontier)
                ids.extend(frontier)
            value = enabled == "true"
            Task.objects.filter(pk__in=ids).update(brave_mode=value)
            runs = list(AgentRun.objects.select_for_update().filter(
                task_id__in=ids, status__in=AgentRun.ACTIVE,
            ).exclude(brave_mode=value))
            AgentRun.objects.filter(pk__in=[run.pk for run in runs]).update(brave_mode=value)
            RunEvent.objects.bulk_create([
                RunEvent(
                    run=run, kind="human brave mode",
                    content=f"Human {'enabled' if value else 'disabled'} Brave Mode via task #{task.pk}.",
                )
                for run in runs
            ])
    except OperationalError as error:
        if not is_sqlite_busy(error):
            raise
        logger.warning("Database busy while changing Brave Mode for task %s", task_id)
        return render(request, "tasks/error.html", {
            "message": "The database is busy. Brave Mode was not changed; reload and try again.",
        }, status=503)
    messages.success(request, f"Brave Mode {'enabled' if enabled == 'true' else 'disabled'} for this task and its descendants.")
    return redirect(reverse("task_detail", args=[task_id]) + "#settings")


@require_POST
def set_brave_mode(request, run_id):
    run_reference = get_object_or_404(AgentRun.objects.only("pk", "task_id"), pk=run_id)
    if run_reference.task_id:
        return render(request, "tasks/error.html", {
            "message": "Brave Mode now affects this task and its descendants. Reload the task before changing it.",
        }, status=409)
    enabled = request.POST.get("enabled")
    previous = request.POST.get("previous")
    if enabled not in ("true", "false") or previous not in ("true", "false"):
        return render(request, "tasks/error.html", {"message": "Invalid Brave Mode setting."}, status=400)
    if enabled == "true" and request.POST.get("confirmed") != "true":
        return render(request, "tasks/error.html", {"message": "Confirm before enabling Brave Mode."}, status=400)
    try:
        with transaction.atomic():
            if connection.vendor == "sqlite":
                AgentRun.objects.filter(pk=run_id).update(brave_mode=F("brave_mode"))
            run = get_object_or_404(AgentRun.objects.select_for_update(), pk=run_id)
            if run.status not in AgentRun.ACTIVE or run.cancel_requested:
                return render(request, "tasks/error.html", {"message": "This run is no longer available."}, status=409)
            if run.brave_mode != (previous == "true"):
                return render(request, "tasks/error.html", {
                    "message": "Brave Mode changed. Reload the run before trying again.",
                }, status=409)
            if run.brave_mode != (enabled == "true"):
                run.brave_mode = enabled == "true"
                run.save(update_fields=["brave_mode"])
                RunEvent.objects.create(
                    run=run, kind="human brave mode",
                    content=f"Human {'enabled' if run.brave_mode else 'disabled'} Brave Mode for this run.",
                )
    except OperationalError as error:
        if not is_sqlite_busy(error):
            raise
        logger.warning("Database busy while changing Brave Mode for run %s", run_id)
        return render(request, "tasks/error.html", {
            "message": "The database is busy. Brave Mode was not changed; reload and try again.",
        }, status=503)
    messages.success(request, f"Brave Mode {'enabled' if enabled == 'true' else 'disabled'} for this run.")
    return redirect("project_run_detail", run_id=run.pk)
