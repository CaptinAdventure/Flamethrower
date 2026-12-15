import asyncio
import logging
import threading
from django.db import close_old_connections, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from .acp import RESERVED_RUN_STATUSES, worker_capacity
from .agent import run_agent
from .architect_checks import investigation_is_current
from .models import AcpEndpoint, AgentQuestion, AgentRun, RunEvent, Task, WorkerPresence
from .questions import QUESTION_PAUSE

logger = logging.getLogger(__name__)
_wake = threading.Event()


def wake_scheduler():
    _wake.set()


def recover_interrupted_runs():
    with transaction.atomic():
        AgentRun.objects.filter(status__in=AgentRun.EXECUTING).update(
            status=AgentRun.Status.INTERRUPTED,
            error="Application stopped during this run. The agent may still be working; inspect before retrying.",
            finished_at=timezone.now(),
        )
        questions = AgentQuestion.objects.filter(
            outcome=AgentQuestion.Outcome.PENDING, run__status=AgentRun.Status.INTERRUPTED,
        )
        affected_tasks = list(questions.values_list("run__task_id", flat=True))
        questions.update(outcome=AgentQuestion.Outcome.CANCELLED)
        Task.objects.filter(pk__in=affected_tasks, automatic_pause_reason=QUESTION_PAUSE).exclude(
            runs__questions__outcome=AgentQuestion.Outcome.PENDING,
        ).update(
            automatic_pause_reason="The agent run did not complete normally. Inspect it before continuing.",
            updated_at=timezone.now(),
        )


def claim_next_run():
    if not AgentRun.objects.filter(status=AgentRun.Status.PENDING, cancel_requested=False).exists():
        return None
    with transaction.atomic():
        if connection.vendor == "sqlite":
            AcpEndpoint.objects.update(priority=F("priority"))
        endpoints = list(AcpEndpoint.objects.select_for_update().filter(
            enabled=True, last_error="",
        ).order_by("priority", "id"))
        from flamethrower.rabbit_presence import discovery_available

        presences = {p.worker_id: p for p in WorkerPresence.objects.filter(worker_id__in=[e.worker_id for e in endpoints])}
        now = timezone.now()
        discovery = discovery_available()
        for run in AgentRun.objects.select_for_update().filter(
                status=AgentRun.Status.PENDING, cancel_requested=False,
        ).filter(Q(dispatch_after__isnull=True) | Q(dispatch_after__lte=now)).select_related("task").order_by("id"):
            task = run.task
            if task is not None and task.manual_paused:
                continue
            if task is not None and task.kind == Task.Kind.EPIC and run.stage == Task.Stage.TESTING:
                run.status = AgentRun.Status.CANCELLED
                run.error = "Epic Testing was removed; continuing to Review instead."
                run.finished_at = now
                run.save(update_fields=["status", "error", "finished_at"])
                RunEvent.objects.create(run=run, kind="status", content=run.error)
                from .automation import continue_automatic_task

                transaction.on_commit(lambda task_id=task.pk: continue_automatic_task(task_id))
                continue
            if task is None and run.stage == AgentRun.PROJECT and not investigation_is_current(run):
                run.status = AgentRun.Status.CANCELLED
                run.error = "Pending investigation was not dispatched because its Architect proposal is no longer current."
                run.finished_at = timezone.now()
                run.save(update_fields=["status", "error", "finished_at"])
                RunEvent.objects.create(run=run, kind="status", content=run.error)
                continue
            if task is not None and task.automatic_pause_reason:
                continue
            if task is not None and task.kind == Task.Kind.TASK and run.stage in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
                from .dependencies import execution_block_reason

                if execution_block_reason(task):
                    continue
            if task is not None and task.kind == Task.Kind.EPIC and run.stage == Task.Stage.REVIEW:
                from .dependencies import epic_gate_ready

                if not epic_gate_ready(task):
                    continue
            if (
                    run.initial_prompt is None or (task is None and run.stage != AgentRun.PROJECT)
                    or (task is not None and (
                    task.finished or task.status != Task.Status.READY or task.stage != run.stage
                    or task.version != run.task_version or task.work_cycle != run.work_cycle
            ))
            ):
                run.status = AgentRun.Status.CANCELLED
                run.error = "Pending run was not dispatched because its prompt or task state is no longer valid."
                run.finished_at = timezone.now()
                run.save(update_fields=["status", "error", "finished_at"])
                if task:
                    Task.objects.filter(pk=task.pk, automatic_pause_reason="").update(
                        automatic_pause_reason=run.error, updated_at=timezone.now(),
                    )
                continue
            for endpoint in endpoints:
                if run.acp_endpoint_id is not None and run.acp_endpoint_id != endpoint.pk:
                    continue
                presence = presences.get(endpoint.worker_id)
                limit, reason = worker_capacity(endpoint, presence, discovery=discovery, now=now)
                if reason:
                    continue
                count = AgentRun.objects.filter(
                    acp_endpoint=endpoint, status__in=RESERVED_RUN_STATUSES,
                ).count()
                if count >= limit:
                    continue
                run.acp_endpoint = endpoint
                if run.default_models_snapshot is not None:
                    run.model_id = run.default_models_snapshot["models"].get(str(endpoint.pk), "")
                run.worker_instance_id = presence.instance_id
                run.dispatch_after = None
                run.status = AgentRun.Status.RUNNING
                run.save(update_fields=["acp_endpoint", "model_id", "worker_instance_id", "dispatch_after", "status"])
                return run
    return None


def execute_run(run):
    endpoint = run.acp_endpoint
    if endpoint is None:
        raise RuntimeError("The run has no assigned ACP endpoint.")

    def work():
        try:
            asyncio.run(run_agent(run.pk, run.initial_prompt, endpoint.pk, run.stage))
            from .automation import continue_automatic_run

            if run.task_id is not None and not AgentRun.objects.filter(pk=run.pk, status=AgentRun.Status.PENDING).exists():
                continue_automatic_run(run.pk)
        except Exception as error:
            logger.exception("Agent worker for run %s failed", run.pk)
            with transaction.atomic():
                AgentRun.objects.filter(pk=run.pk, status__in=AgentRun.EXECUTING).update(
                    status=AgentRun.Status.INTERRUPTED,
                    error=f"Agent worker failed: {error}",
                    finished_at=timezone.now(),
                )
                Task.objects.filter(pk=run.task_id, automatic_pause_reason="").update(
                    automatic_pause_reason="The agent worker failed. Inspect the run before continuing.",
                    updated_at=timezone.now(),
                )
        finally:
            close_old_connections()

    thread = threading.Thread(target=work, name=f"agent-run-{run.pk}", daemon=True)
    thread.start()
    return thread


def start_scheduler():
    stop = threading.Event()

    def schedule():
        while not stop.is_set():
            try:
                close_old_connections()
                run = claim_next_run()
                if run is None:
                    _wake.wait(1)
                    _wake.clear()
                    continue
                try:
                    execute_run(run)
                except Exception as error:
                    logger.exception("Could not start agent run %s", run.pk)
                    AgentRun.objects.filter(pk=run.pk, status__in=AgentRun.EXECUTING).update(
                        status=AgentRun.Status.INTERRUPTED,
                        error=f"Could not start worker: {error}",
                        finished_at=timezone.now(),
                    )
                    Task.objects.filter(pk=run.task_id, automatic_pause_reason="").update(
                        automatic_pause_reason="The agent worker could not start. Inspect the error before continuing.",
                        updated_at=timezone.now(),
                    )
            except Exception:
                logger.exception("Agent scheduler failed; retrying.")
                stop.wait(1)
            finally:
                close_old_connections()

    thread = threading.Thread(target=schedule, name="agent-scheduler", daemon=True)
    thread.start()
    return stop, thread
