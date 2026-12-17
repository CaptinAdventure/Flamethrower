import hashlib
import hmac
from django.contrib import messages
from django.db import connection, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .api_support import action_error
from .detail import task_detail
from ..acp import AcpUnavailable, create_run
from ..automation import gate_advance_stage, retire_epic_testing, workflow_action_blocked, workflow_continue_block_reason
from ..forms import GateDecisionForm, RecommendationForm, ReworkForm, StageForm
from ..models import AgentRun, Approval, GateDecision, Task
from ..recommendations import final_agent_report, recommendation_evidence


@require_POST
def set_workflow_pause(request, task_id):
    form = StageForm(request.POST)
    desired = request.POST.get("paused")
    if not form.is_valid() or desired not in ("0", "1"):
        return action_error(request, "Invalid workflow pause request.", 400)
    paused = desired == "1"
    with transaction.atomic():
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task_id).update(stage_version=F("stage_version"))
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.is_stale(form.cleaned_data["version"], form.cleaned_data["stage_version"]) or task.manual_paused == paused:
            return action_error(request, "The task changed. Reload before changing its pause.", 409)
        if not paused:
            parent_id = task.parent_id
            seen = {task.pk}
            while parent_id and parent_id not in seen:
                seen.add(parent_id)
                parent = Task.objects.get(pk=parent_id)
                if parent.manual_paused:
                    return action_error(request, f"Resume parent task #{parent.pk} first.", 409)
                parent_id = parent.parent_id
        ids = [task.pk]
        seen = set(ids)
        frontier = ids[:]
        while frontier:
            children = list(Task.objects.select_for_update().filter(parent_id__in=frontier).order_by("pk"))
            frontier = [child.pk for child in children if child.pk not in seen]
            seen.update(frontier)
            ids.extend(frontier)
        changed_ids = list(Task.objects.filter(pk__in=ids).exclude(manual_paused=paused).values_list("pk", flat=True))
        Task.objects.filter(pk__in=changed_ids).update(
            manual_paused=paused, stage_version=F("stage_version") + 1, updated_at=timezone.now(),
        )
        action = "paused" if paused else "resumed"
        Approval.objects.bulk_create([
            Approval(task_id=pk, kind=Approval.Kind.PAUSE, content=f"Workflow {action} by human on task #{task.pk}.")
            for pk in changed_ids
        ])
        if not paused:
            def resume_workflows():
                from ..agent_scheduler import wake_scheduler
                from ..automation import continue_automatic_task

                wake_scheduler()
                changed_set = set(changed_ids)
                for pk in ids:
                    if pk in changed_set:
                        continue_automatic_task(pk)

            transaction.on_commit(resume_workflows)
    return redirect("task_detail", task_id=task_id)


def completed_developer_run(task, run):
    return bool(
        task.stage == Task.Stage.DEVELOPER and task.approval_state == Task.ApprovalState.PLAN_APPROVED
        and run and run.stage == Task.Stage.DEVELOPER and run.status == AgentRun.Status.COMPLETED
        and run.task_version == task.version and run.work_cycle == task.work_cycle
    )


@require_POST
def approve_request(request, task_id, *, actor="human"):
    form = StageForm(request.POST)
    if not form.is_valid():
        return action_error(request, "Invalid request approval.", 400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        from ..breakdown import EPIC_CHILD_REVISION_PAUSE

        pause_reason = (
            EPIC_CHILD_REVISION_PAUSE
            if getattr(request, "_project_planning", False) and task.automatic_pause_reason == EPIC_CHILD_REVISION_PAUSE
            else ""
        )
        changed = Task.objects.filter(
            pk=task_id, approval_state=Task.ApprovalState.DRAFT, stage__in=(Task.Stage.DRAFT, Task.Stage.ARCHITECT),
            status=Task.Status.READY, version=form.cleaned_data["version"],
            stage_version=form.cleaned_data["stage_version"],
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            approval_state=Task.ApprovalState.SCOPE_APPROVED, stage=Task.Stage.ARCHITECT,
            stage_version=F("stage_version") + 1, automatic_pause_reason=pause_reason, updated_at=timezone.now(),
        )
        if not changed:
            return action_error(request, "The task changed or is not ready for request approval. Reload it first.", 409)
        prefix = "MCP agent approved the request.\n\n" if actor == "mcp" else ""
        Approval.objects.create(task=task, kind=Approval.Kind.SCOPE, content=f"{prefix}{task.title}\n\n{task.request}")
    from ..automation import continue_automatic_task

    if getattr(request, "_project_planning", False):
        transaction.on_commit(lambda: continue_automatic_task(task_id))
    else:
        continue_automatic_task(task_id)
    return redirect("task_detail", task_id=task_id)


@require_POST
def approve_plan(request, task_id, *, actor="human"):
    version_form = StageForm(request.POST)
    if not version_form.is_valid():
        return action_error(request, "Invalid approval request.", 400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if not task.plan.strip():
            return action_error(request, "Write a plan before approving it.", 400)
        from ..breakdown import EPIC_CHILD_REVISION_PAUSE

        pause_reason = (
            EPIC_CHILD_REVISION_PAUSE
            if getattr(request, "_project_planning", False) and task.automatic_pause_reason == EPIC_CHILD_REVISION_PAUSE
            else ""
        )
        next_stage = Task.Stage.BREAKDOWN if task.kind == Task.Kind.EPIC else Task.Stage.DEVELOPER
        changed = Task.objects.filter(
            pk=task_id, approval_state=Task.ApprovalState.SCOPE_APPROVED,
            stage=Task.Stage.ARCHITECT, status=Task.Status.READY, version=version_form.cleaned_data["version"],
            stage_version=version_form.cleaned_data["stage_version"],
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=next_stage,
            stage_version=F("stage_version") + 1, version=F("version") + 1,
            automatic_pause_reason=pause_reason, updated_at=timezone.now(),
        )
        if not changed:
            return action_error(request, "The task changed or is not ready for this approval. Reload it first.", 409)
        content = f"Request: {task.title}\n\n{task.request}\n\nPlan:\n{task.plan}"
        if actor == "mcp":
            content = "MCP agent approved the plan.\n\n" + content
        Approval.objects.create(task=task, kind=Approval.Kind.PLAN, content=content)
    from ..automation import continue_automatic_task

    if getattr(request, "_project_planning", False):
        transaction.on_commit(lambda: continue_automatic_task(task_id))
    else:
        continue_automatic_task(task_id)
    return redirect("task_detail", task_id=task_id)


@require_POST
def continue_task(request, task_id):
    form = StageForm(request.POST)
    if not form.is_valid():
        return render(request, "tasks/error.html", {"message": "Invalid workflow continuation request."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.is_stale(form.cleaned_data["version"], form.cleaned_data["stage_version"]):
            return render(request, "tasks/error.html", {"message": "The task changed. Reload before continuing the workflow."}, status=409)
        if task.manual_paused:
            return render(request, "tasks/error.html", {"message": "Resume the paused workflow before continuing."}, status=409)
        retire_epic_testing(task)
        current_run = task.runs.first()
        reason = workflow_continue_block_reason(task, current_run)
        if reason:
            return render(request, "tasks/error.html", {"message": reason}, status=409)
        task.automatic_pause_reason = ""
        task.updated_at = timezone.now()
        task.save(update_fields=["automatic_pause_reason", "updated_at"])
    from ..automation import continue_automatic_task

    continue_automatic_task(task_id)
    return redirect("task_detail", task_id=task_id)


@require_POST
def advance_stage(request, task_id):
    form = StageForm(request.POST)
    if not form.is_valid():
        return render(request, "tasks/error.html", {"message": "Invalid stage transition."}, status=400)
    continue_automation = False
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.kind == Task.Kind.TASK and task.stage == Task.Stage.DEVELOPER:
            from ..dependencies import execution_block_reason

            reason = execution_block_reason(task)
            if reason:
                return action_error(request, reason, 409)
        if workflow_action_blocked(task):
            return render(request, "tasks/error.html", {"message": "The workflow is already advancing. Wait for it to pause before making a manual decision."},
                          status=409)
        if task.stage == Task.Stage.DRAFT:
            next_stage = Task.Stage.ARCHITECT
        elif task.stage == Task.Stage.DEVELOPER:
            run = task.runs.first()
            if not completed_developer_run(task, run):
                return render(request, "tasks/error.html", {"message": "A completed developer run for the approved plan is required."}, status=409)
            next_stage = Task.Stage.TESTING
            continue_automation = True
        else:
            return render(request, "tasks/error.html", {"message": "This stage cannot advance using that action."}, status=409)
        changed = Task.objects.filter(
            pk=task_id, stage=task.stage, status=Task.Status.READY, version=form.cleaned_data["version"],
            stage_version=form.cleaned_data["stage_version"],
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            stage=next_stage,
            stage_version=F("stage_version") + 1, updated_at=timezone.now(),
            **({"automatic_pause_reason": ""} if task.stage == Task.Stage.DEVELOPER else {}),
        )
        if not changed:
            return render(request, "tasks/error.html", {"message": "The task changed or a run needs attention. Reload before advancing."}, status=409)
        content = (
            f"Human approved Developer run #{run.pk} and advanced to Testing."
            if task.stage == Task.Stage.DEVELOPER
            else f"Human advanced from {task.get_stage_display()} to {Task.Stage(next_stage).label}."
        )
        Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=content)
    if continue_automation:
        from ..automation import continue_automatic_task

        continue_automatic_task(task_id)
    return redirect("task_detail", task_id=task_id)


@require_POST
def refuse_developer(request, task_id):
    form = ReworkForm(request.POST)
    if not form.is_valid():
        response = task_detail(request, task_id, rework_form=form)
        response.status_code = 400
        return response
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if workflow_action_blocked(task):
            return render(request, "tasks/error.html", {"message": "The workflow is already advancing. Wait for it to pause before making a manual decision."},
                          status=409)
        previous = task.runs.first()
        if not completed_developer_run(task, previous) or task.status != Task.Status.READY or task.finished:
            return render(request, "tasks/error.html", {"message": "No current completed Developer run is available for refusal."}, status=409)
        note = f"Human refused Developer run #{previous.pk} and requested rework:\n{form.cleaned_data['reason']}"
        try:
            run = create_run(
                task, stage=Task.Stage.DEVELOPER, task_version=task.version,
                work_cycle=task.work_cycle + 1,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
                context_snapshot=note,
            )
        except AcpUnavailable as error:
            form.add_error(None, str(error))
            response = task_detail(request, task_id, rework_form=form)
            response.status_code = 409
            return response
        changed = Task.objects.filter(
            pk=task_id, stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
            status=Task.Status.READY, version=form.cleaned_data["version"],
            stage_version=form.cleaned_data["stage_version"],
        ).update(
            stage_version=F("stage_version") + 1, work_cycle=F("work_cycle") + 1,
            rework_note=note, automatic_pause_reason="", updated_at=timezone.now(),
        )
        if not changed:
            run.delete()
            return render(request, "tasks/error.html", {"message": "The task changed. Reload before refusing the run."}, status=409)
        Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=note)
    from ..automation import _launch

    _launch(run)
    return redirect("task_detail", task_id=task_id)


@require_POST
def start_run(request, task_id):
    version_form = StageForm(request.POST)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.kind == Task.Kind.TASK and task.stage in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
            from ..dependencies import execution_block_reason

            reason = execution_block_reason(task)
            if reason:
                return action_error(request, reason, 409)
        if task.kind == Task.Kind.EPIC and task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
            from ..dependencies import epic_gate_ready

            if not epic_gate_ready(task):
                return action_error(request, "Finish or abandon all epic tasks before integration gates.", 409)
            if task.gate_decisions.filter(
                    stage=task.stage, task_version=task.version, work_cycle=task.work_cycle, advanced=False,
            ).exists():
                return action_error(request, "Reconcile the epic breakdown before rerunning this gate.", 409)
        if workflow_action_blocked(task):
            return render(request, "tasks/error.html", {"message": "The workflow is already advancing. Wait for it to pause before starting a manual run."}, status=409)
        if (
                not version_form.is_valid() or task.is_stale(version_form.cleaned_data["version"], version_form.cleaned_data["stage_version"])
                or task.approval_state != Task.ApprovalState.PLAN_APPROVED or task.finished
                or task.status != Task.Status.READY
                or task.stage not in (Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW)
        ):
            return render(request, "tasks/error.html", {"message": "Approve the current request and plan and reload the current stage before starting."}, status=409)
        if completed_developer_run(task, task.runs.first()):
            return render(request, "tasks/error.html", {"message": "Approve or refuse the completed Developer run first."}, status=409)
        testing_decision = task.gate_decisions.filter(
            stage=Task.Stage.TESTING, task_version=task.version, work_cycle=task.work_cycle,
        ).first()
        context = task.rework_note if task.stage == Task.Stage.DEVELOPER else ""
        if task.kind == Task.Kind.TASK and task.stage == Task.Stage.REVIEW and testing_decision:
            source = "Agent-reported" if testing_decision.automatic else "MCP agent-recorded" if testing_decision.recorded_by == "mcp" else "Human-recorded"
            context = f"{source} testing result: {testing_decision.get_result_display()}\nEvidence: {testing_decision.evidence}\nWaiver: {testing_decision.waiver or 'None'}"
        try:
            run = create_run(
                task, stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
                context_snapshot=context,
            )
        except AcpUnavailable as error:
            return render(request, "tasks/error.html", {"message": str(error)}, status=409)
        if task.automatic_pause_reason:
            Task.objects.filter(pk=task.pk).update(automatic_pause_reason="")
    from ..agent_scheduler import wake_scheduler
    try:
        wake_scheduler()
    except RuntimeError as error:
        run.status = AgentRun.Status.INTERRUPTED
        run.error = f"Could not start worker: {error}"
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "error", "finished_at"])
    return redirect("task_detail", task_id=task_id)


@require_POST
def finish_task(request, task_id):
    get_object_or_404(Task, pk=task_id)
    return render(request, "tasks/error.html", {"message": "Record the current gate result before finishing."}, status=409)


def save_gate_decision(task, form, source_run=None, *, actor="human"):
    """Record the gate decision; return an error message, or "" when saved."""
    advance = form.cleaned_data["action"] == "advance"
    if task.kind == Task.Kind.EPIC:
        from ..dependencies import epic_gate_ready

        if not epic_gate_ready(task):
            return "Every child task must be finished or abandoned before recording the epic gate."
        failed = task.gate_decisions.filter(
            stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
            result=GateDecision.Result.FAILED, advanced=False,
        ).exists()
        if advance:
            if form.cleaned_data["result"] == GateDecision.Result.PASSED:
                if failed:
                    return "This epic failed the gate. Reconcile the breakdown or record a human waiver."
            elif actor != "human":
                return "Only a human can waive a recorded failed epic gate."
            elif not failed:
                return "Only a recorded failed epic gate can be waived."
            elif form.cleaned_data["result"] != GateDecision.Result.FAILED:
                return "The waiver must preserve the failed result."
            elif form.cleaned_data["gate_action"] != "waiver":
                return "Select Waiver / Force to accept the failed result."
    else:
        from ..dependencies import execution_block_reason

        reason = execution_block_reason(task)
        if reason:
            return reason
    next_stage = gate_advance_stage(task) if advance else task.stage
    if advance and task.status != Task.Status.READY:
        return "Only a ready task can advance."
    changed = Task.objects.filter(
        pk=task.pk, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=task.stage,
        version=form.cleaned_data["version"], stage_version=form.cleaned_data["stage_version"],
    ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
        stage=next_stage,
        status=Task.Status.DONE if next_stage == Task.Stage.FINISHED else task.status,
        automatic_pause_reason="" if advance else task.automatic_pause_reason,
        stage_version=F("stage_version") + 1, updated_at=timezone.now(),
    )
    if not changed:
        return "The task changed or a run needs attention. Reload before recording the gate."
    GateDecision.objects.create(
        task=task, source_run=source_run, stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
        result=form.cleaned_data["result"], evidence=form.cleaned_data["evidence"],
        waiver=form.cleaned_data["waiver"], advanced=advance, recorded_by=actor,
    )
    if next_stage == Task.Stage.FINISHED:
        who = "MCP agent" if actor == "mcp" else "Human"
        Approval.objects.create(task=task, kind=Approval.Kind.FINISH, content=f"{who} recorded the {task.get_stage_display()} gate and marked the task finished.")
    return ""


def gate_saved_response(request, task, form):
    advance = form.cleaned_data["action"] == "advance"
    if advance:
        from ..automation import continue_automatic_task
        from ..dependencies import wake_dependents

        if gate_advance_stage(task) == Task.Stage.FINISHED:
            wake_dependents(task.pk)
        else:
            continue_automatic_task(task.pk)
    outcome = (
        ("Advanced to Review." if gate_advance_stage(task) == Task.Stage.REVIEW else "Task finished.")
        if advance else "Stage unchanged."
    )
    result = GateDecision.Result(form.cleaned_data["result"]).label
    messages.success(request, f"{task.get_stage_display()} result saved: {result}. {outcome}")
    return redirect("task_detail", task_id=task.pk)


@require_POST
def record_gate(request, task_id, *, actor="human"):
    form = GateDecisionForm(request.POST)
    if not form.is_valid():
        if actor == "mcp":
            return action_error(request, "Invalid gate decision.", 400, errors=form.errors)
        response = task_detail(request, task_id, gate_form=form)
        response.status_code = 400
        return response
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if workflow_action_blocked(task):
            return action_error(request, "The workflow is already advancing. Wait for it to pause before recording a manual gate result.", 409)
        if task.stage not in (Task.Stage.TESTING, Task.Stage.REVIEW):
            return action_error(request, "There is no testing or review gate to record.", 409)
        error = save_gate_decision(task, form, actor=actor)
        if error:
            return action_error(request, error, 409)
    return gate_saved_response(request, task, form)


@require_POST
def accept_recommendation(request, task_id):
    form = RecommendationForm(request.POST)
    if not form.is_valid():
        return render(request, "tasks/error.html", {"message": "Invalid recommendation request."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if workflow_action_blocked(task):
            return render(request, "tasks/error.html", {"message": "The workflow is already advancing. Wait for it to pause before accepting a recommendation manually."},
                          status=409)
        run = task.runs.first()
        if (
                task.stage not in (Task.Stage.TESTING, Task.Stage.REVIEW)
                or not run or run.pk != form.cleaned_data["run_id"]
                or run.stage != task.stage or run.status != AgentRun.Status.COMPLETED
                or run.task_version != task.version or run.work_cycle != task.work_cycle
        ):
            return render(request, "tasks/error.html", {"message": "This recommendation is no longer current. Reload the task."}, status=409)
        report = final_agent_report(list(run.events.all()))
        digest = hashlib.sha256(report["text"].encode("utf-8")).hexdigest()
        recommendation = report["recommendation"]
        if (
                not hmac.compare_digest(digest, form.cleaned_data["report_hash"])
                or not recommendation
                or recommendation["result"] != GateDecision.Result.PASSED
                or recommendation["recommendation"] != "advance"
        ):
            return render(request, "tasks/error.html", {"message": "The agent did not provide a current passing recommendation to accept."}, status=409)
        decision_form = GateDecisionForm({
            "version": form.cleaned_data["version"], "stage_version": form.cleaned_data["stage_version"],
            "result": GateDecision.Result.PASSED, "evidence": recommendation_evidence(run, recommendation),
            "waiver": "", "action": "advance",
        })
        if not decision_form.is_valid():
            return render(request, "tasks/error.html", {"message": "The recommendation could not be recorded."}, status=400)
        error = save_gate_decision(task, decision_form, source_run=run)
        if error:
            return render(request, "tasks/error.html", {"message": error}, status=409)
    return gate_saved_response(request, task, decision_form)


@require_POST
def return_to_developer(request, task_id):
    form = ReworkForm(request.POST)
    if not form.is_valid():
        response = task_detail(request, task_id, rework_form=form)
        response.status_code = 400
        return response
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if workflow_action_blocked(task):
            return render(request, "tasks/error.html", {"message": "The workflow is already advancing. Wait for it to pause before requesting manual rework."},
                          status=409)
        if task.stage not in (Task.Stage.TESTING, Task.Stage.REVIEW):
            return render(request, "tasks/error.html", {"message": "Rework is only available from Testing or Review."}, status=409)
        if task.kind == Task.Kind.EPIC:
            return render(request, "tasks/error.html", {"message": "Amend or add child tasks before rerunning the epic gates."}, status=409)
        decision = task.gate_decisions.filter(stage=task.stage, task_version=task.version, work_cycle=task.work_cycle).first()
        note = f"Human requested rework from {task.get_stage_display()}:\n{form.cleaned_data['reason']}"
        if decision:
            source = "agent-reported" if decision.automatic else "MCP agent-recorded" if decision.recorded_by == "mcp" else "human-recorded"
            note += f"\n\nLatest {source} {task.get_stage_display()} result: {decision.get_result_display()}\nEvidence: {decision.evidence}"
            if decision.waiver:
                note += f"\nWaiver: {decision.waiver}"
        changed = Task.objects.filter(
            pk=task_id, stage=task.stage, approval_state=Task.ApprovalState.PLAN_APPROVED, status=Task.Status.READY,
            version=form.cleaned_data["version"], stage_version=form.cleaned_data["stage_version"],
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            stage=Task.Stage.DEVELOPER,
            stage_version=F("stage_version") + 1,
            work_cycle=F("work_cycle") + 1, rework_note=note,
            automatic_pause_reason="", updated_at=timezone.now(),
        )
        if not changed:
            return render(request, "tasks/error.html", {"message": "The task changed or a run needs attention. Reload before returning to Developer."}, status=409)
        Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=note)
    from ..automation import continue_automatic_task

    continue_automatic_task(task_id)
    return redirect("task_detail", task_id=task_id)


@require_POST
@transaction.atomic
def reopen_task(request, task_id):
    task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
    if task.parent_id:
        parent = Task.objects.select_for_update().get(pk=task.parent_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=parent.pk).update(stage_version=F("stage_version"))
        if parent.kind == Task.Kind.EPIC and parent.stage != Task.Stage.IMPLEMENTATION:
            return render(request, "tasks/error.html", {"message": "Reconcile the epic before reopening a child task."}, status=409)
    from ..dependencies import has_running_dependents

    if has_running_dependents(task):
        return render(request, "tasks/error.html", {"message": "A dependent task is running. Stop it before reopening this prerequisite."}, status=409)
    version_form = StageForm(request.POST)
    if not version_form.is_valid():
        return render(request, "tasks/error.html", {"message": "Invalid reopen request."}, status=400)
    next_stage = (
        (Task.Stage.REVIEW if task.kind == Task.Kind.EPIC else Task.Stage.TESTING) if task.approval_state == Task.ApprovalState.PLAN_APPROVED else
        Task.Stage.ARCHITECT if task.approval_state == Task.ApprovalState.SCOPE_APPROVED else Task.Stage.DRAFT
    )
    changed = Task.objects.filter(
        pk=task_id, status=Task.Status.DONE, stage=Task.Stage.FINISHED, version=version_form.cleaned_data["version"],
        stage_version=version_form.cleaned_data["stage_version"], approval_state=task.approval_state,
    ).update(
        stage=next_stage, status=Task.Status.READY,
        stage_version=F("stage_version") + 1,
        **({"work_cycle": F("work_cycle") + 1} if next_stage == Task.Stage.ARCHITECT or (
            task.kind == Task.Kind.TASK and task.approval_state == Task.ApprovalState.PLAN_APPROVED
        ) else {}),
        automatic_pause_reason="Task reopened. Review its current state before continuing the workflow.",
        updated_at=timezone.now(),
    )
    if not changed:
        return render(request, "tasks/error.html", {"message": "The task changed. Reload it before reopening."}, status=409)
    return redirect("task_detail", task_id=task_id)
