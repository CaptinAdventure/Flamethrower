from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from .acp import AcpUnavailable, create_run
from .models import AgentQuestion, AgentRun, Approval, ArchitectInvestigation, GateDecision, RunEvent, Task
from .recommendations import developer_complete, final_agent_report, parse_no_work, recommendation_evidence


def gate_advance_stage(task):
    if task.kind == Task.Kind.EPIC and task.stage == Task.Stage.TESTING:
        return Task.Stage.REVIEW
    return Task.Stage.FINISHED


def workflow_action_blocked(task):
    return not task.manual_paused and not task.automatic_pause_reason and task.approval_state == Task.ApprovalState.PLAN_APPROVED


def workflow_continue_block_reason(task, current_run):
    if task.manual_paused:
        return "Resume the paused workflow before continuing."
    if task.finished or task.status != Task.Status.READY:
        return "Set the task to Ready before continuing the workflow."
    if current_run:
        if current_run.status == AgentRun.Status.INTERRUPTED:
            return "Inspect and acknowledge the interrupted run before continuing the workflow."
        if current_run.status in AgentRun.ACTIVE:
            if (
                    current_run.status in (AgentRun.Status.WAITING, AgentRun.Status.WAITING_ANSWER)
                    or current_run.permissions.filter(resolved=False).exists()
                    or task.automatic_pause_reason
            ):
                return "Resolve the current run before continuing the workflow."
            return "A run is already active."
    if task.approval_state == Task.ApprovalState.DRAFT or task.stage == Task.Stage.DRAFT:
        return "Approve the request before continuing the workflow."
    matching_run = bool(
        current_run and current_run.stage == task.stage
        and current_run.task_version == task.version and current_run.work_cycle == task.work_cycle
        and current_run.status == AgentRun.Status.COMPLETED
    )
    if task.stage == Task.Stage.ARCHITECT and task.approval_state == Task.ApprovalState.SCOPE_APPROVED:
        if matching_run and parse_no_work(final_agent_report(list(current_run.events.all()))["text"])[0]:
            return ""
        if task.plan.strip() or matching_run:
            return "Review and approve a plan before continuing the workflow."
        return ""
    if task.approval_state != Task.ApprovalState.PLAN_APPROVED:
        return "Approve the request and plan before continuing the workflow."
    if task.kind == Task.Kind.EPIC and task.stage == Task.Stage.TESTING:
        return ""
    if task.kind == Task.Kind.TASK and task.stage in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
        from .dependencies import execution_block_reason

        reason = execution_block_reason(task)
        if reason:
            return reason
    if task.stage == Task.Stage.DEVELOPER and matching_run and task.automatic_pause_reason:
        return "Approve or refuse the completed Developer run before continuing the workflow."
    if task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
        counts = task.automatic_gate_returns
        count = counts.get(task.stage, 0) if isinstance(counts, dict) else 0
        if task.automatic_pause_reason and isinstance(count, int) and count >= 3:
            return "Choose a gate action to resolve the repeated-return checkpoint before continuing the workflow."
        decision = task.gate_decisions.filter(
            stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
        ).first()
        if decision and not decision.advanced:
            return "Resolve the recorded gate result with a gate action before continuing the workflow."
        if matching_run:
            recommendation = final_agent_report(list(current_run.events.all()))["recommendation"]
            if task.automatic_pause_reason or not recommendation or recommendation["recommendation"] == "hold":
                return "Choose a gate action and save your decision before continuing the workflow."
    return ""


def _pause(task_id, reason):
    Task.objects.filter(
        pk=task_id, automatic_pause_reason="",
    ).update(automatic_pause_reason=reason, updated_at=timezone.now())


def retire_epic_testing(task):
    """Caller holds the task lock; preserve executing or unacknowledged runs."""
    if task.kind != Task.Kind.EPIC or task.stage != Task.Stage.TESTING:
        return False
    if connection.vendor == "sqlite":
        Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
    now = timezone.now()
    pending = task.runs.select_for_update().filter(stage=Task.Stage.TESTING, status=AgentRun.Status.PENDING)
    ids = list(pending.values_list("pk", flat=True))
    pending.filter(pk__in=ids).update(
        status=AgentRun.Status.CANCELLED, finished_at=now,
        error="Epic Testing was removed; continuing to Review instead.",
    )
    RunEvent.objects.bulk_create([
        RunEvent(run_id=pk, kind="status", content="Epic Testing was removed; continuing to Review instead.")
        for pk in ids
    ])
    if task.runs.filter(status__in=(*AgentRun.EXECUTING, AgentRun.Status.INTERRUPTED)).exists():
        return False
    Task.objects.filter(pk=task.pk).update(
        stage=Task.Stage.REVIEW, stage_version=F("stage_version") + 1, updated_at=now,
    )
    Approval.objects.create(
        task=task, kind=Approval.Kind.STAGE,
        content="Epic Testing was removed. Continuing to Review; existing testing history is retained.",
    )
    task.refresh_from_db()
    return True


def _run_context(task):
    if task.stage == Task.Stage.DEVELOPER:
        return task.rework_note
    if task.kind == Task.Kind.TASK and task.stage == Task.Stage.REVIEW:
        decision = task.gate_decisions.filter(
            stage=Task.Stage.TESTING, task_version=task.version, work_cycle=task.work_cycle,
        ).first()
        if decision:
            source = (
                "agent-reported, not independently verified" if decision.automatic else
                "MCP agent-recorded, not independently verified" if decision.recorded_by == "mcp" else
                "human-recorded"
            )
            return (
                f"Testing result ({source}): "
                f"{decision.get_result_display()}\n"
                f"Evidence: {decision.evidence}\nWaiver: {decision.waiver or 'None'}"
            )
    return ""


def _launch(run):
    from .agent_scheduler import wake_scheduler

    try:
        wake_scheduler()
    except RuntimeError as error:
        AgentRun.objects.filter(pk=run.pk).update(
            status=AgentRun.Status.INTERRUPTED,
            error=f"Could not start worker: {error}",
            finished_at=timezone.now(),
        )
        _pause(run.task_id, "The agent worker could not start. Inspect the error before continuing.")


def continue_automatic_task(task_id):
    run_to_process = None
    run_to_launch = None
    with transaction.atomic():
        task = Task.objects.select_for_update().get(pk=task_id)
        if task.manual_paused:
            return
        retire_epic_testing(task)
        if (
                task.automatic_pause_reason or task.finished
                or task.status != Task.Status.READY
                or not (
                (task.approval_state == Task.ApprovalState.SCOPE_APPROVED and task.stage == Task.Stage.ARCHITECT)
                or (task.approval_state == Task.ApprovalState.PLAN_APPROVED and task.stage in (
                Task.Stage.BREAKDOWN, Task.Stage.IMPLEMENTATION,
                Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW,
        ))
        )
        ):
            return
        if task.stage == Task.Stage.IMPLEMENTATION:
            from .dependencies import epic_gate_ready

            if connection.vendor == "sqlite":
                Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
            list(task.children.select_for_update())
            if task.kind != Task.Kind.EPIC or not epic_gate_ready(task):
                return
            Task.objects.filter(pk=task.pk).update(
                stage=Task.Stage.REVIEW,
                stage_version=F("stage_version") + 1, updated_at=timezone.now(),
            )
            task.refresh_from_db()
        if task.kind == Task.Kind.TASK and task.stage in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
            from .dependencies import execution_block_reason

            if execution_block_reason(task):
                return
        if task.kind == Task.Kind.EPIC and task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
            from .dependencies import epic_gate_ready

            if not epic_gate_ready(task):
                return
        current_run = task.runs.first()
        if current_run and current_run.status in AgentRun.ACTIVE:
            if current_run.status == AgentRun.Status.WAITING:
                _pause(task.pk, "Paused for an ACP permission request. Review and resolve it before continuing.")
            elif current_run.status == AgentRun.Status.WAITING_ANSWER:
                _pause(task.pk, "Paused for an agent question. Answer it before continuing.")
            return
        if current_run and current_run.status == AgentRun.Status.INTERRUPTED:
            _pause(task.pk, "The latest agent run was interrupted. Inspect and acknowledge it before continuing.")
            return

        if task.stage in (Task.Stage.ARCHITECT, Task.Stage.BREAKDOWN):
            if (
                    current_run and current_run.status == AgentRun.Status.COMPLETED
                    and current_run.stage == task.stage and current_run.task_version == task.version
                    and current_run.work_cycle == task.work_cycle
            ):
                if task.stage == Task.Stage.ARCHITECT and parse_no_work(final_agent_report(list(current_run.events.all()))["text"])[0]:
                    run_to_process = current_run.pk
                else:
                    return
            else:
                if task.stage == Task.Stage.ARCHITECT and task.plan.strip():
                    return
                run_values = {
                    "stage": task.stage, "task_version": task.version, "work_cycle": task.work_cycle,
                    "request_snapshot": f"{task.title}\n\n{task.request}", "plan_snapshot": task.plan,
                }
                try:
                    run_to_launch = create_run(task, **run_values)
                except AcpUnavailable as error:
                    _pause(task.pk, str(error))
                    return
        else:
            gate_already_recorded = (
                    task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW)
                    and task.gate_decisions.filter(
                stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
            ).exists()
            )
            if (
                    current_run and current_run.status == AgentRun.Status.COMPLETED
                    and current_run.stage == task.stage and current_run.task_version == task.version
                    and current_run.work_cycle == task.work_cycle
                    and not gate_already_recorded
            ):
                run_to_process = current_run.pk
            else:
                try:
                    run_to_launch = create_run(
                        task,
                        stage=task.stage,
                        task_version=task.version,
                        work_cycle=task.work_cycle,
                        request_snapshot=f"{task.title}\n\n{task.request}",
                        plan_snapshot=task.plan,
                        context_snapshot=_run_context(task),
                    )
                except AcpUnavailable as error:
                    _pause(task.pk, str(error))
                    return

    if run_to_process:
        continue_automatic_run(run_to_process)
    elif run_to_launch:
        _launch(run_to_launch)


def _incremented_gate_returns(task, gate):
    """Return a copy of the task's gate-return counts with gate incremented, and the new count."""
    counts = dict(task.automatic_gate_returns) if isinstance(task.automatic_gate_returns, dict) else {}
    count = counts.get(gate, 0)
    count = (count if isinstance(count, int) and count >= 0 else 0) + 1
    counts[gate] = count
    return counts, count


def _advance_to_gate(task, next_stage, *, is_return):
    counts = dict(task.automatic_gate_returns) if isinstance(task.automatic_gate_returns, dict) else {}
    pause_at_gate = False
    if is_return and task.work_cycle > 0:
        counts, count = _incremented_gate_returns(task, next_stage)
        pause_at_gate = count >= 3

    changed = Task.objects.filter(
        pk=task.pk, approval_state=Task.ApprovalState.PLAN_APPROVED, status=Task.Status.READY,
        stage=task.stage, version=task.version, stage_version=task.stage_version,
    ).update(
        stage=next_stage,
        stage_version=F("stage_version") + 1,
        automatic_gate_returns=counts,
        updated_at=timezone.now(),
    )
    if not changed:
        _pause(task.pk, "The task changed before automation could advance it.")
        return False

    Approval.objects.create(
        task=task,
        kind=Approval.Kind.STAGE,
        content=f"Workflow advanced from {task.get_stage_display()} to {Task.Stage(next_stage).label}.",
    )
    if pause_at_gate:
        _pause(task.pk, f"Paused on the third return to {Task.Stage(next_stage).label}.")
    return True


def _record_gate_return(task_id, gate, work_cycle):
    if work_cycle <= 0:
        return False
    counts, count = _incremented_gate_returns(Task.objects.get(pk=task_id), gate)
    Task.objects.filter(pk=task_id).update(
        automatic_gate_returns=counts,
        updated_at=timezone.now(),
    )
    return count >= 3


def _return_to_developer(task, run, result, evidence):
    note = (
        f"Automatic rework from {task.get_stage_display()}: run #{run.pk} reported "
        f"{GateDecision.Result(result).label} and recommended rework (agent-reported, not independently verified).\n"
        f"Evidence: {evidence}"
    )
    changed = Task.objects.filter(
        pk=task.pk, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=task.stage,
        status=Task.Status.READY, version=task.version, stage_version=task.stage_version,
    ).update(
        stage=Task.Stage.DEVELOPER, stage_version=F("stage_version") + 1,
        work_cycle=F("work_cycle") + 1, rework_note=note, updated_at=timezone.now(),
    )
    if not changed:
        _pause(task.pk, "The task changed before automation could return it to Developer.")
        return False
    Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=note)
    return True


def _complete_no_work(task, run, outcome):
    if (
            task.stage != Task.Stage.ARCHITECT or task.approval_state != Task.ApprovalState.SCOPE_APPROVED
            or run.task_version != task.version or run.work_cycle != task.work_cycle
            or task.runs.first().pk != run.pk or run.cancel_requested
            or task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
            or ArchitectInvestigation.objects.filter(
                proposal_check__run__task=task, run__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED),
            ).exists()
            or run.questions.filter(outcome=AgentQuestion.Outcome.PENDING).exists()
            or run.permissions.filter(resolved=False).exists()
    ):
        _pause(task.pk, "The no-work report is not current or a run needs attention. Inspect it before completing the task.")
        return
    from .dependencies import blockers, execution_block_reason, wake_dependents

    if task.kind == Task.Kind.TASK:
        reason = execution_block_reason(task)
        if reason:
            _pause(task.pk, reason)
            return
    elif blockers(task).exists() or task.children.exclude(status__in=(Task.Status.DONE, Task.Status.ABANDONED)).exists():
        _pause(task.pk, "Resolve unfinished Epic children and prerequisites before accepting the no-work report.")
        return
    changed = Task.objects.filter(
        pk=task.pk, stage=Task.Stage.ARCHITECT, approval_state=Task.ApprovalState.SCOPE_APPROVED,
        status=Task.Status.READY, version=task.version, stage_version=task.stage_version,
    ).update(status=Task.Status.DONE, stage_version=F("stage_version") + 1, updated_at=timezone.now())
    if not changed:
        _pause(task.pk, "The task changed before the no-work report could be applied.")
        return
    AgentRun.objects.filter(pk=run.pk, automation_processed_at__isnull=True).update(automation_processed_at=timezone.now())
    Approval.objects.create(
        task=task, kind=Approval.Kind.FINISH,
        content=(
            f"Automatically finished: Architect run #{run.pk} reported no work required "
            "(agent-reported, not independently verified).\n\n"
            f"Reason: {outcome['reason']}\n\nEvidence:\n{outcome['evidence']}"
        ),
    )
    transaction.on_commit(lambda task_id=task.pk: wake_dependents(task_id))


def continue_automatic_run(run_id):
    should_continue = False
    with transaction.atomic():
        run = AgentRun.objects.select_related("task").get(pk=run_id)
        task = Task.objects.select_for_update().get(pk=run.task_id)
        if run.automation_processed_at:
            return
        if task.manual_paused or task.automatic_pause_reason or task.finished or task.status != Task.Status.READY:
            return
        if run.stage in (Task.Stage.ARCHITECT, Task.Stage.BREAKDOWN):
            if run.stage == Task.Stage.ARCHITECT and run.status == AgentRun.Status.COMPLETED:
                no_work, error = parse_no_work(final_agent_report(list(run.events.all()))["text"])
                if error:
                    _pause(task.pk, error)
                    return
                if no_work:
                    _complete_no_work(task, run, no_work)
                    return
            if run.status == AgentRun.Status.COMPLETED:
                AgentRun.objects.filter(pk=run.pk, automation_processed_at__isnull=True).update(
                    automation_processed_at=timezone.now(),
                )
            if run.status != AgentRun.Status.COMPLETED:
                _pause(task.pk, f"The {run.get_stage_display()} run did not complete normally. Inspect it before continuing.")
            return
        if task.approval_state != Task.ApprovalState.PLAN_APPROVED:
            _pause(task.pk, "The request and plan are not approved. Review and approve them before continuing.")
            return
        if task.runs.first().pk != run.pk:
            _pause(task.pk, "A newer agent run exists. Inspect the task before continuing.")
            return
        if run.status != AgentRun.Status.COMPLETED:
            reason = (
                "Paused for an ACP permission request. Review and resolve it before continuing."
                if run.status == AgentRun.Status.WAITING
                else "The agent run did not complete normally. Inspect it before continuing."
            )
            _pause(task.pk, reason)
            return
        if (
                run.stage != task.stage or run.task_version != task.version
                or run.work_cycle != task.work_cycle
        ):
            _pause(task.pk, "The completed run no longer matches the task's current stage or approved plan.")
            return
        if task.kind == Task.Kind.TASK:
            from .dependencies import execution_block_reason

            if execution_block_reason(task):
                return
        if task.kind == Task.Kind.EPIC and task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
            from .dependencies import epic_gate_ready

            if not epic_gate_ready(task):
                _pause(task.pk, "Epic children changed. Reconcile them before running integration gates.")
                return
        processed = AgentRun.objects.filter(
            pk=run.pk, automation_processed_at__isnull=True,
        ).update(automation_processed_at=timezone.now())
        if not processed:
            return

        if task.kind == Task.Kind.EPIC and task.stage == Task.Stage.TESTING:
            should_continue = retire_epic_testing(task)
        elif task.stage == Task.Stage.DEVELOPER:
            if not (
                    developer_complete(final_agent_report(list(run.events.all()))["text"])
                    or run.questions.filter(outcome=AgentQuestion.Outcome.OVERRIDDEN).exists()
            ):
                _pause(task.pk, "The Developer run has no explicit completion signal. Inspect it before continuing.")
                return
            should_continue = _advance_to_gate(task, Task.Stage.TESTING, is_return=True)
        elif task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
            report = final_agent_report(list(run.events.all()))
            recommendation = report["recommendation"]
            if not recommendation:
                _pause(task.pk, "The gate report is missing or invalid. Review it and record a manual decision.")
                return

            evidence = recommendation_evidence(run, recommendation)
            result = recommendation["result"]
            action = recommendation["recommendation"]
            existing = GateDecision.objects.filter(
                task=task, source_run=run, stage=task.stage,
                task_version=task.version, work_cycle=task.work_cycle,
            ).first()

            if result == GateDecision.Result.PASSED and action == "advance":
                next_stage = gate_advance_stage(task)
                changed = Task.objects.filter(
                    pk=task.pk, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=task.stage,
                    status=Task.Status.READY, version=task.version, stage_version=task.stage_version,
                ).update(
                    stage=next_stage,
                    status=Task.Status.DONE if next_stage == Task.Stage.FINISHED else Task.Status.READY,
                    stage_version=F("stage_version") + 1,
                    updated_at=timezone.now(),
                )
                if not changed:
                    _pause(task.pk, "The task changed before automation could record the gate.")
                    return
                if not existing:
                    GateDecision.objects.create(
                        task=task, source_run=run, stage=task.stage,
                        task_version=task.version, work_cycle=task.work_cycle,
                        result=result, evidence=evidence, advanced=True, automatic=True,
                    )
                if next_stage == Task.Stage.REVIEW:
                    Approval.objects.create(
                        task=task, kind=Approval.Kind.STAGE,
                        content="Workflow advanced from Testing to Review after a passing agent recommendation.",
                    )
                    should_continue = True
                    if _record_gate_return(task.pk, Task.Stage.REVIEW, task.work_cycle):
                        _pause(task.pk, "Paused on the third return to Review.")
                        should_continue = False
                else:
                    Approval.objects.create(
                        task=task, kind=Approval.Kind.FINISH,
                        content=f"Workflow finished the task after a passing {task.get_stage_display()} recommendation.",
                    )
                    from .dependencies import wake_dependents

                    transaction.on_commit(lambda task_id=task.pk: wake_dependents(task_id))
            else:
                if not existing:
                    GateDecision.objects.create(
                        task=task, source_run=run, stage=task.stage,
                        task_version=task.version, work_cycle=task.work_cycle,
                        result=result, evidence=evidence, advanced=False, automatic=True,
                    )
                if action == "rework" and task.kind == Task.Kind.TASK and task.stage == Task.Stage.TESTING:
                    should_continue = _return_to_developer(task, run, result, evidence)
                else:
                    _pause(task.pk, "Review the gate recommendation and record a manual decision before continuing.")
        else:
            _pause(task.pk, "The workflow cannot continue from this task stage.")

    if should_continue:
        continue_automatic_task(run.task_id)
