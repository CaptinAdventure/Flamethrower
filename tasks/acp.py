import asyncio
from acp.interfaces import Client
from asgiref.sync import sync_to_async
from datetime import timedelta
from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.utils import timezone

import acp
from flamethrower.rabbit_transport import WorkerUnavailableBeforeStart, connect_worker, open_worker
from .agent_prompts import build_initial_prompt
from .db import is_sqlite_busy
from .models import AcpEndpoint, AgentRun, RunEvent, Task, WorkerPresence


class AcpUnavailable(Exception):
    pass


RESERVED_RUN_STATUSES = (*AgentRun.EXECUTING, AgentRun.Status.INTERRUPTED)
MAX_CHAT_PROMPT_BYTES = 1024 * 1024


def unmatched_worker_presences():
    return WorkerPresence.objects.exclude(worker_id__in=AcpEndpoint.objects.values("worker_id"))


def default_model_snapshot(stage, *, automatic_routing):
    models = {
        str(pk): defaults[stage]
        for pk, defaults in AcpEndpoint.objects.filter(enabled=True).values_list("pk", "default_models")
        if isinstance(defaults, dict) and isinstance(defaults.get(stage), str) and defaults[stage]
    }
    return {"models": models, "automatic_routing": automatic_routing}


def create_run(task, **values):
    """Prepare a durable run and its exact initial prompt in one transaction."""
    try:
        with transaction.atomic():
            task = Task.objects.select_for_update().get(pk=task.pk)
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=task.pk).update(priority=F("priority"))
            if task.manual_paused:
                raise AcpUnavailable("Resume the paused workflow before starting a run.")
            stage = values.get("stage")
            if task.kind == Task.Kind.TASK and stage in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
                from .dependencies import execution_block_reason

                reason = execution_block_reason(task)
                if reason:
                    raise AcpUnavailable(reason)
            if task.kind == Task.Kind.EPIC and stage == Task.Stage.DEVELOPER:
                raise AcpUnavailable("Epic work must be performed by child tasks.")
            if task.kind == Task.Kind.EPIC and stage == Task.Stage.TESTING:
                raise AcpUnavailable("Epic Testing was removed. Continue the workflow to Review.")
            if task.kind == Task.Kind.EPIC and stage == Task.Stage.REVIEW:
                from .dependencies import epic_gate_ready

                if not epic_gate_ready(task):
                    raise AcpUnavailable("Finish or abandon all epic tasks before integration gates.")
            if task.model_endpoint_id:
                endpoint = AcpEndpoint.objects.filter(pk=task.model_endpoint_id, enabled=True).first()
                if endpoint is None:
                    raise AcpUnavailable("The model's selected worker is disabled or no longer exists. Update AI Settings.")
            elif task.acp_selection == Task.AcpSelection.EXPLICIT:
                if not task.selected_acp_endpoint_id:
                    raise AcpUnavailable("Select an ACP endpoint before starting this task.")
                endpoint = AcpEndpoint.objects.filter(pk=task.selected_acp_endpoint_id, enabled=True).first()
                if endpoint is None:
                    raise AcpUnavailable("The selected ACP is disabled or no longer exists.")
            else:
                endpoint = None
                if not AcpEndpoint.objects.filter(enabled=True).exists():
                    raise AcpUnavailable("No enabled ACP is configured.")
            if task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
                raise AcpUnavailable("This task already has an active run or an interruption awaiting acknowledgement.")
            run = AgentRun.objects.create(
                acp_endpoint=endpoint, task=task, model_id=task.model_id,
                brave_mode=task.brave_mode,
                default_models_snapshot=(
                    None if task.model_id else default_model_snapshot(stage, automatic_routing=endpoint is None)
                ), **values,
            )
            run.initial_prompt = build_initial_prompt(run)
            run.save(update_fields=["initial_prompt"])
            if run.brave_mode:
                RunEvent.objects.create(run=run, kind="human brave mode", content="Brave Mode enabled for this run at creation.")
            return run
    except OperationalError as error:
        if is_sqlite_busy(error):
            raise AcpUnavailable("The database is busy while reserving an ACP session. Retry the run.") from error
        raise


def create_project_run(request_text, endpoint=None, *, mode=AgentRun.ProjectMode.INQUIRY, brave_mode=False,
                       context_snapshot="", model_id=""):
    if mode not in AgentRun.ProjectMode.values:
        raise ValueError("Invalid project run mode.")
    with transaction.atomic():
        if endpoint is not None:
            endpoint = AcpEndpoint.objects.filter(pk=endpoint.pk, enabled=True).first()
            if endpoint is None:
                raise AcpUnavailable("The selected ACP is disabled or no longer exists.")
        elif not AcpEndpoint.objects.filter(enabled=True).exists():
            raise AcpUnavailable("No enabled ACP is configured.")
        run = AgentRun.objects.create(
            task=None, stage=AgentRun.PROJECT, task_version=0, request_snapshot=request_text,
            plan_snapshot="", context_snapshot=context_snapshot, acp_endpoint=endpoint, project_mode=mode, brave_mode=brave_mode,
            model_id=model_id,
            default_models_snapshot=(
                default_model_snapshot(AgentRun.PROJECT, automatic_routing=endpoint is None)
                if not model_id and mode in (AgentRun.ProjectMode.INQUIRY, AgentRun.ProjectMode.CHAT) else None
            ),
        )
        run.initial_prompt = build_initial_prompt(run)
        if mode == AgentRun.ProjectMode.CHAT and len(run.initial_prompt.encode("utf-8")) > MAX_CHAT_PROMPT_BYTES:
            raise ValueError(f"Chat context exceeds the {MAX_CHAT_PROMPT_BYTES}-byte prompt limit.")
        run.save(update_fields=["initial_prompt"])
        if run.brave_mode:
            RunEvent.objects.create(run=run, kind="human brave mode", content="Human enabled Brave Mode when starting this project run.")
        return run


def endpoint_reserved_runs():
    return AgentRun.objects.filter(status__in=RESERVED_RUN_STATUSES)


def endpoint_status(endpoint, reserved_count=0, *, limit=None):
    if not endpoint.enabled:
        return "Disabled"
    if reserved_count >= (endpoint.session_limit if limit is None else limit):
        return "Busy"
    if endpoint.last_error:
        return "Unavailable"
    if endpoint.last_checked_at is None:
        return "Unknown"
    return "Available"


def worker_capacity(endpoint, presence, *, discovery, now=None):
    from flamethrower.presence_protocol import TIMEOUT

    if not discovery:
        return None, "Worker discovery unavailable"
    if presence is None or presence.last_seen < (now or timezone.now()) - timedelta(seconds=TIMEOUT):
        return None, "Worker offline or presence stale"
    if presence.version != 3 or presence.session_limit is None:
        return None, "Worker upgrade required"
    return min(endpoint.session_limit, presence.session_limit), ""


def pending_capacity(run):
    """Return why a pending run is waiting and the reserved runs holding full endpoints."""
    from flamethrower.rabbit_presence import discovery_available

    endpoints = AcpEndpoint.objects.filter(enabled=True)
    if run.acp_endpoint_id:
        endpoints = endpoints.filter(pk=run.acp_endpoint_id)
    endpoints = list(endpoints.order_by("priority", "id"))
    if not endpoints:
        return "No enabled ACP is configured.", []
    presences = {p.worker_id: p for p in WorkerPresence.objects.filter(worker_id__in=[e.worker_id for e in endpoints])}
    reasons = []
    holders = []
    for endpoint in endpoints:
        limit, reason = worker_capacity(endpoint, presences.get(endpoint.worker_id), discovery=discovery_available())
        if reason:
            reasons.append(f"{endpoint.name}: {reason}")
        elif endpoint.last_error:
            reasons.append(f"{endpoint.name}: connection check failed")
        else:
            reserved = list(
                endpoint_reserved_runs().filter(acp_endpoint=endpoint).exclude(pk=run.pk)
                .select_related("task").order_by("pk")
            )
            if len(reserved) < limit:
                return "Waiting for the scheduler.", []
            reasons.append(f"{endpoint.name}: all {limit} sessions reserved")
            holders.extend(reserved)
    return "; ".join(reasons), holders


def pending_capacity_reason(run):
    return pending_capacity(run)[0]


def dispatch_preflight(run_id, endpoint_id):
    from flamethrower.rabbit_presence import discovery_available

    run = AgentRun.objects.get(pk=run_id)
    endpoint = AcpEndpoint.objects.get(pk=endpoint_id)
    if not endpoint.enabled:
        return "ACP endpoint is disabled."
    if endpoint.last_error:
        return "ACP connection check failed."
    presence = WorkerPresence.objects.filter(worker_id=endpoint.worker_id).first()
    limit, reason = worker_capacity(endpoint, presence, discovery=discovery_available())
    if reason:
        return reason
    if run.worker_instance_id != presence.instance_id:
        return "Worker restarted; waiting for current worker presence."
    if endpoint_reserved_runs().filter(acp_endpoint=endpoint).count() > limit:
        return "Worker capacity was reduced before the session started."
    return ""


def mark_endpoint_checked(endpoint_id, error=None):
    now = timezone.now()
    updates = {"last_checked_at": now, "last_error": error or "", "updated_at": now}
    if error is None:
        updates["last_success_at"] = now
    AcpEndpoint.objects.filter(pk=endpoint_id).update(**updates)


def task_acp_state(task):
    if task.model_endpoint_id:
        endpoint = task.model_endpoint
        return {
            "acp_issue": "" if endpoint.enabled else "The model's selected worker is disabled. Update AI Settings.",
            "acp_selection_label": f"{endpoint.name} ({endpoint.address}) · Model: {task.model_id}",
        }
    if task.acp_selection == Task.AcpSelection.EXPLICIT:
        endpoint = task.selected_acp_endpoint
        if not endpoint:
            return {"acp_issue": "No ACP is selected.", "acp_selection_label": "No ACP selected"}
        return {
            "acp_issue": "" if endpoint.enabled else "The selected ACP is disabled.",
            "acp_selection_label": f"{endpoint.name} ({endpoint.address})",
        }
    return {
        "acp_issue": "" if AcpEndpoint.objects.filter(enabled=True).exists() else "No enabled ACP is configured.",
        "acp_selection_label": "Automatic — highest-priority available ACP",
    }


async def _check_endpoint_connection(endpoint):
    from django.conf import settings

    class ProbeClient(Client):
        async def session_update(self, session_id, update, **kwargs):
            return None

    reader = writer = connection = None
    try:
        presence = await sync_to_async(WorkerPresence.objects.get, thread_sensitive=True)(worker_id=endpoint.worker_id)
        reader, writer = await open_worker(endpoint.worker_id, instance_id=presence.instance_id)
        connection = connect_worker(ProbeClient(), reader, writer, use_unstable_protocol=True)
        initialized = await asyncio.wait_for(
            connection.initialize(protocol_version=acp.PROTOCOL_VERSION), timeout=30,
        )
        if initialized.protocol_version != acp.PROTOCOL_VERSION:
            raise RuntimeError(f"Unsupported ACP protocol version: {initialized.protocol_version}")
        session = await asyncio.wait_for(
            connection.new_session(cwd=str(settings.PROJECT_PATH), mcp_servers=[]), timeout=60,
        )
        return session
    finally:
        if connection:
            await connection.close()
        if writer:
            writer.close()
            await writer.wait_closed()


def check_endpoint_connection(endpoint):
    from .model_selection import cache_endpoint_models, session_models

    try:
        session = asyncio.run(_check_endpoint_connection(endpoint))
    except WorkerUnavailableBeforeStart:
        raise
    except Exception as error:
        mark_endpoint_checked(endpoint.pk, str(error) or type(error).__name__)
        raise
    mark_endpoint_checked(endpoint.pk)
    models, _ = session_models(session)
    cache_endpoint_models(endpoint, models)
