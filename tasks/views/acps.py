import json
import logging
import os
import sys
from datetime import timedelta
from decimal import Decimal
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST, require_safe
from pathlib import Path

from flamethrower.rabbit_transport import WorkerCapacityUnavailable, WorkerUnavailableBeforeStart
from .usage import format_cost_amount
from ..acp import RESERVED_RUN_STATUSES, check_endpoint_connection, endpoint_status, unmatched_worker_presences, worker_capacity
from ..forms import AcpEndpointForm, SafeReadPathsForm
from ..mcp_permissions import valid_mcp_kind
from ..models import AcpEndpoint, AgentRun, RepositorySettings, WorkerPresence

logger = logging.getLogger(__name__)


def _presence_status(presence, *, available, cutoff):
    if not available:
        return "Discovery unavailable"
    if presence is None:
        return "Not seen"
    return "Connected" if presence.last_seen >= cutoff else "Stale / offline"


def _endpoint_row(endpoint, presence, reserved_runs, *, available, cutoff):
    capacity, capacity_reason = worker_capacity(endpoint, presence, discovery=available)
    return {
        "endpoint": endpoint,
        "runs": reserved_runs,
        "status": capacity_reason if endpoint.enabled and capacity_reason else endpoint_status(endpoint, len(reserved_runs), limit=capacity),
        "presence": presence,
        "presence_status": _presence_status(presence, available=available, cutoff=cutoff),
        "capacity": capacity,
    }


@require_safe
def agent_mcp_configuration(request):
    executable = Path(sys.executable)
    if not executable.is_absolute():
        return HttpResponse(
            "Cannot determine the Python environment running Flamethrower.\n",
            content_type="text/plain; charset=utf-8", status=503,
        )
    command = executable.parent / ("flamethrower-mcp.exe" if os.name == "nt" else "flamethrower-mcp")
    if not command.is_file() or not os.access(command, os.X_OK):
        return HttpResponse(
            f"MCP executable not found or not executable: {command}\n"
            "Install Flamethrower in the Python environment running this server and restart it.\n",
            content_type="text/plain; charset=utf-8", status=503,
        )
    config = {
        "mcpServers": {
            "flamethrower": {
                "type": "local",
                "command": str(command),
            },
        },
    }
    return HttpResponse(
        "The MCP server uses its working directory as the project. Restart or reload the client after saving; "
        "keep Flamethrower running. To use a different project, add its absolute path as an argument.\n\n"
        + json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        content_type="text/plain; charset=utf-8",
    )


def acp_list(request):
    from flamethrower.presence_protocol import TIMEOUT
    from flamethrower.rabbit_presence import discovery_available

    endpoints = list(AcpEndpoint.objects.all())
    available = discovery_available()
    cutoff = timezone.now() - timedelta(seconds=TIMEOUT)
    presences = {presence.worker_id: presence for presence in WorkerPresence.objects.all()}

    runs = AgentRun.objects.filter(
        acp_endpoint__in=endpoints, status__in=RESERVED_RUN_STATUSES,
    ).select_related("task").order_by("-id")
    current_runs = {endpoint.pk: [] for endpoint in endpoints}
    for run in runs:
        current_runs[run.acp_endpoint_id].append(run)
    rows = []
    for endpoint in endpoints:
        reserved_runs = current_runs[endpoint.pk]
        presence = presences.get(endpoint.worker_id)
        rows.append(_endpoint_row(endpoint, presence, reserved_runs, available=available, cutoff=cutoff))
    unknown_workers = [
        {"presence": presence, "status": _presence_status(presence, available=available, cutoff=cutoff)}
        for presence in unmatched_worker_presences()
    ]
    return render(request, "tasks/acp/list.html", {
        "rows": rows,
        "discovery_available": available,
        "unknown_workers": unknown_workers,
    })


@require_GET
def credit_reporting(request):
    endpoints = list(AcpEndpoint.objects.all())
    usage_now = timezone.localtime(timezone.now())
    usage_period_start = usage_now.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0,
    )
    usage_by_endpoint = {
        endpoint.pk: {
            "costs": {},
            "total_tokens": None,
            "input_tokens": None,
            "output_tokens": None,
            "token_runs": 0,
            "runs_without_cost": [],
        }
        for endpoint in endpoints
    }
    usage_runs = AgentRun.objects.filter(
        acp_endpoint__in=endpoints,
        created_at__gte=usage_period_start,
        created_at__lte=usage_now,
    ).select_related("task", "acp_endpoint", "usage_snapshot").order_by("created_at", "id")
    for run in usage_runs:
        summary = usage_by_endpoint[run.acp_endpoint_id]
        usage = getattr(run, "usage_snapshot", None)
        if usage and usage.total_tokens is not None:
            summary["token_runs"] += 1
            for name in ("total_tokens", "input_tokens", "output_tokens"):
                value = getattr(usage, name)
                if value is not None:
                    summary[name] = (summary[name] or 0) + value
        if usage and usage.cost_amount is not None and usage.cost_currency:
            currency_summary = summary["costs"].setdefault(
                usage.cost_currency, {"amount": Decimal("0"), "runs": []},
            )
            currency_summary["amount"] += usage.cost_amount
            currency_summary["formatted_amount"] = format_cost_amount(currency_summary["amount"])
            currency_summary["runs"].append(run)
        else:
            summary["runs_without_cost"].append(run)
    return render(request, "tasks/credit_reporting.html", {
        "rows": [{"endpoint": endpoint, "usage": usage_by_endpoint[endpoint.pk]} for endpoint in endpoints],
        "usage_period_start": usage_period_start,
    })


def _render_permission_settings(request, safe_read_paths_form=None, status=200):
    repository_settings = RepositorySettings.objects.get(pk=1)
    return render(request, "tasks/permission_settings.html", {
        "allow_safe_operations": repository_settings.allow_safe_operations,
        "permission_judge_enabled": settings.PERMISSION_JUDGE_ENABLED,
        "allowed_command_prefixes": repository_settings.allowed_command_prefixes,
        "worker_allowed_command_prefixes": repository_settings.worker_allowed_command_prefixes,
        "command_path_rules": repository_settings.allowed_command_path_prefixes,
        "allowed_mcp_tools": repository_settings.allowed_mcp_tools,
        "allowed_fetch_domains": repository_settings.allowed_fetch_domains,
        "safe_read_paths": repository_settings.safe_read_paths,
        "safe_read_paths_form": safe_read_paths_form if safe_read_paths_form is not None else SafeReadPathsForm(),
    }, status=status)


@require_GET
def permission_settings(request):
    return _render_permission_settings(request)


@require_GET
def acp_detail(request, endpoint_id):
    from flamethrower.presence_protocol import TIMEOUT
    from flamethrower.rabbit_presence import discovery_available

    endpoint = get_object_or_404(AcpEndpoint, pk=endpoint_id)
    available = discovery_available()
    cutoff = timezone.now() - timedelta(seconds=TIMEOUT)
    presence = WorkerPresence.objects.filter(worker_id=endpoint.worker_id).first()
    runs = endpoint.runs.select_related("task").order_by("-id")
    reserved_runs = list(runs.filter(status__in=RESERVED_RUN_STATUSES))
    return render(request, "tasks/acp/detail.html", {
        "row": _endpoint_row(endpoint, presence, reserved_runs, available=available, cutoff=cutoff),
        "recent_runs": Paginator(runs, 25).get_page(request.GET.get("page")),
    })


@require_GET
def acp_pending_status(request):
    return JsonResponse({"pending": unmatched_worker_presences().exists()})


@require_POST
def acp_add_discovered(request, presence_id):
    from flamethrower.rabbit_presence import discovery_available

    presence = get_object_or_404(WorkerPresence, pk=presence_id)
    if AcpEndpoint.objects.filter(worker_id=presence.worker_id).exists():
        return render(request, "tasks/error.html", {"message": "This worker already has an endpoint."}, status=409)
    base = f"Worker {presence.worker_id}"
    name = base
    suffix = 2
    while AcpEndpoint.objects.filter(name=name).exists():
        name = f"{base} ({suffix})"
        suffix += 1
    try:
        with transaction.atomic():
            endpoint = AcpEndpoint.objects.create(name=name, worker_id=presence.worker_id, enabled=True)
    except IntegrityError:
        return render(request, "tasks/error.html", {"message": "This worker or endpoint name was added concurrently. Refresh and retry."}, status=409)
    messages.success(request, "Worker approved and enabled.")
    _, reason = worker_capacity(endpoint, presence, discovery=discovery_available())
    if not reason and endpoint.runs.filter(status__in=RESERVED_RUN_STATUSES).exists():
        reason = "The worker has an active run or unacknowledged interruption."
    if reason:
        messages.warning(request, f"Could not query the new worker: {reason}; check its connection when available.")
    else:
        try:
            check_endpoint_connection(endpoint)
        except WorkerCapacityUnavailable:
            messages.warning(request, "The new worker is busy; check its connection when capacity is available.")
        except WorkerUnavailableBeforeStart as error:
            messages.warning(request, f"Could not query the new worker: {error}")
        except Exception as error:
            logger.exception("Could not query newly approved worker %s", endpoint.pk)
            messages.error(request, f"Worker approved, but its connection check failed: {str(error) or type(error).__name__}")
        else:
            endpoint.refresh_from_db(fields=["available_models"])
            if endpoint.available_models:
                messages.success(request, f"Discovered {len(endpoint.available_models)} model choices for {endpoint.name}.")
            else:
                messages.warning(request, "The new worker does not advertise selectable models.")
    return redirect("acp_list")


@require_POST
def set_safe_operations(request):
    value = request.POST.get("allow_safe_operations")
    if value not in ("true", "false"):
        return render(request, "tasks/error.html", {
            "message": "Invalid repository permission setting.",
        }, status=400)
    enabled = value == "true"
    with transaction.atomic():
        changed = RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=enabled)
        if not changed:
            return render(request, "tasks/error.html", {
                "message": "Repository settings are unavailable.",
            }, status=409)
    messages.success(
        request,
        "Automatic safe read/search approvals enabled." if enabled
        else "Automatic safe read/search approvals disabled.",
    )
    return redirect("permission_settings")


@require_POST
def set_safe_read_paths(request):
    form = SafeReadPathsForm(request.POST)
    if not form.is_valid():
        return _render_permission_settings(request, safe_read_paths_form=form, status=400)
    with transaction.atomic():
        changed = RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations"))
        if not changed:
            return render(request, "tasks/error.html", {
                "message": "Repository settings are unavailable.",
            }, status=409)
        repository_settings = RepositorySettings.objects.get(pk=1)
        entry = form.cleaned_data["safe_read_paths"]
        if any(saved["path"] == entry["path"] for saved in repository_settings.safe_read_paths):
            form.add_error("safe_read_paths", "This resolved path is already saved.")
            return _render_permission_settings(request, safe_read_paths_form=form, status=400)
        repository_settings.safe_read_paths.append(entry)
        repository_settings.save(update_fields=["safe_read_paths"])
    messages.success(request, "Additional automatic read/search path saved.")
    return redirect("permission_settings")


@require_POST
def remove_safe_read_path(request):
    entry = {"path": request.POST.get("path"), "kind": request.POST.get("kind")}
    with transaction.atomic():
        if not RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations")):
            return render(request, "tasks/error.html", {"message": "Repository settings are unavailable."}, status=409)
        repository_settings = RepositorySettings.objects.get(pk=1)
        if entry not in repository_settings.safe_read_paths:
            return render(request, "tasks/error.html", {"message": "The path is no longer saved."}, status=409)
        repository_settings.safe_read_paths.remove(entry)
        repository_settings.save(update_fields=["safe_read_paths"])
    messages.success(request, "Additional automatic read/search path removed.")
    return redirect("permission_settings")


@require_POST
def remove_fetch_domain(request):
    domain = request.POST.get("domain")
    with transaction.atomic():
        if not RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations")):
            return render(request, "tasks/error.html", {"message": "Repository settings are unavailable."}, status=409)
        repository_settings = RepositorySettings.objects.get(pk=1)
        if domain not in repository_settings.allowed_fetch_domains:
            return render(request, "tasks/error.html", {"message": "The domain is no longer saved."}, status=409)
        repository_settings.allowed_fetch_domains.remove(domain)
        repository_settings.save(update_fields=["allowed_fetch_domains"])
    messages.success(request, "Fetch domain removed.")
    return redirect("permission_settings")


@require_POST
def remove_command_prefix(request):
    prefix = request.POST.get("prefix")
    scope = request.POST.get("scope", "local")
    kind = request.POST.get("kind", "command")
    if scope not in ("local", "worker") or kind not in ("command", "path"):
        return render(request, "tasks/error.html", {"message": "Invalid command rule scope."}, status=400)
    field = (
        "allowed_command_path_prefixes" if kind == "path"
        else "worker_allowed_command_prefixes" if scope == "worker" else "allowed_command_prefixes"
    )
    with transaction.atomic():
        if not RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations")):
            return render(request, "tasks/error.html", {"message": "Repository settings are unavailable."}, status=409)
        repository_settings = RepositorySettings.objects.get(pk=1)
        rules = getattr(repository_settings, field)
        prefixes = rules.get(scope, []) if kind == "path" and isinstance(rules, dict) else rules
        if not isinstance(prefixes, list):
            return render(request, "tasks/error.html", {"message": "Command rules are invalid."}, status=409)
        if prefix not in prefixes:
            return render(request, "tasks/error.html", {"message": "The command prefix is no longer saved."}, status=409)
        path_rules = repository_settings.allowed_command_path_prefixes
        if kind == "command" and (
                not isinstance(path_rules, dict) or not isinstance(path_rules.get(scope, []), list)
        ):
            return render(request, "tasks/error.html", {"message": "Command path-access rules are invalid."}, status=409)
        prefixes.remove(prefix)
        update_fields = [field]
        if kind == "command" and prefix in path_rules.get(scope, []):
            path_rules[scope].remove(prefix)
            update_fields.append("allowed_command_path_prefixes")
        repository_settings.save(update_fields=update_fields)
    messages.success(request, "Command prefix removed.")
    return redirect("permission_settings")


@require_POST
def remove_mcp_rule(request):
    server = request.POST.get("server")
    scope = request.POST.get("scope")
    if scope not in ("tool", "server"):
        return render(request, "tasks/error.html", {"message": "Invalid MCP rule."}, status=400)
    rule = {"server": server, "tool": request.POST.get("tool") if scope == "tool" else None}
    mismatch = request.POST.get("kind_mismatch")
    intermediate = request.POST.get("intermediate_kind")
    if mismatch is not None:
        parts = mismatch.split(":")
        if (
                len(parts) != 2 or not all(valid_mcp_kind(kind) for kind in parts)
                or (intermediate is not None and not valid_mcp_kind(intermediate))
                or (parts[0] == parts[1] and intermediate is None)
        ):
            return render(request, "tasks/error.html", {"message": "Invalid MCP rule kind mismatch."}, status=400)
        rule["kindMismatch"] = {"origin": parts[0], "permission": parts[1]}
        if intermediate is not None:
            rule["kindMismatch"]["intermediate"] = intermediate
    elif intermediate is not None:
        return render(request, "tasks/error.html", {"message": "Invalid MCP rule kind mismatch."}, status=400)
    with transaction.atomic():
        if not RepositorySettings.objects.filter(pk=1).update(allow_safe_operations=F("allow_safe_operations")):
            return render(request, "tasks/error.html", {"message": "Repository settings are unavailable."}, status=409)
        settings = RepositorySettings.objects.get(pk=1)
        if rule not in settings.allowed_mcp_tools:
            return render(request, "tasks/error.html", {"message": "The MCP rule is no longer saved."}, status=409)
        settings.allowed_mcp_tools.remove(rule)
        settings.save(update_fields=["allowed_mcp_tools"])
    messages.success(request, "MCP rule removed.")
    return redirect("permission_settings")


@require_http_methods(["GET", "POST"])
def acp_create(request):
    form = AcpEndpointForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except IntegrityError:
            form.add_error(None, "An ACP with this name or worker ID already exists.")
        else:
            messages.success(request, "ACP endpoint created.")
            return redirect("acp_list")
    return render(request, "tasks/acp/form.html", {"form": form, "creating": True})


@require_http_methods(["GET", "POST"])
def acp_edit(request, endpoint_id):
    endpoint = get_object_or_404(AcpEndpoint, pk=endpoint_id)
    previous_worker_id = endpoint.worker_id
    form = AcpEndpointForm(request.POST or None, instance=endpoint)
    if request.method == "POST" and form.is_valid():
        try:
            form.save()
        except IntegrityError:
            form.add_error(None, "An ACP with this name or worker ID already exists.")
        else:
            if endpoint.worker_id != previous_worker_id:
                AcpEndpoint.objects.filter(pk=endpoint.pk).update(available_models=[], models_checked_at=None)
            messages.success(request, "ACP endpoint updated.")
            return redirect("acp_list")
    return render(request, "tasks/acp/form.html", {"form": form, "endpoint": endpoint})


@require_http_methods(["GET", "POST"])
def acp_delete(request, endpoint_id):
    endpoint = get_object_or_404(AcpEndpoint, pk=endpoint_id)
    if request.method == "POST":
        if endpoint.enabled:
            return render(request, "tasks/error.html", {
                "message": "Disable this ACP before deleting it.",
            }, status=409)
        if endpoint.runs.exists():
            return render(request, "tasks/error.html", {
                "message": "This ACP has run history. Reassign or delete its tasks and preserve the endpoint for run history.",
            }, status=409)
        if endpoint.selected_tasks.exists() or endpoint.model_tasks.exists():
            return render(request, "tasks/error.html", {
                "message": "Reassign tasks that explicitly select this ACP or one of its models before deleting it.",
            }, status=409)
        endpoint.delete()
        messages.success(request, "ACP endpoint deleted.")
        return redirect("acp_list")
    return render(request, "tasks/acp/delete.html", {"endpoint": endpoint})


@require_POST
def acp_check(request, endpoint_id):
    endpoint = get_object_or_404(AcpEndpoint, pk=endpoint_id)
    if not endpoint.enabled:
        return render(request, "tasks/error.html", {
            "message": "Enable this ACP before checking its connection.",
        }, status=409)
    from flamethrower.rabbit_presence import discovery_available

    presence = WorkerPresence.objects.filter(worker_id=endpoint.worker_id).first()
    _, reason = worker_capacity(endpoint, presence, discovery=discovery_available())
    if reason:
        return render(request, "tasks/error.html", {"message": reason}, status=409)
    if AgentRun.objects.filter(
            acp_endpoint=endpoint, status__in=RESERVED_RUN_STATUSES,
    ).exists():
        return render(request, "tasks/error.html", {
            "message": "Cannot check this ACP while it has an active run or unacknowledged interruption.",
        }, status=409)
    try:
        check_endpoint_connection(endpoint)
    except WorkerCapacityUnavailable:
        messages.error(request, "The worker is busy; try the connection check again when capacity is available.")
    except WorkerUnavailableBeforeStart as error:
        messages.error(request, str(error))
    except Exception as error:
        logger.exception("ACP endpoint check failed for endpoint %s", endpoint.pk)
        messages.error(request, f"ACP connection check failed: {error}")
    else:
        messages.success(request, "ACP connection initialized successfully.")
    return redirect("acp_list")
