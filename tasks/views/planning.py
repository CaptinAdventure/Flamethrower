import hashlib
import hmac
from django.contrib import messages
from django.db import connection, transaction
from django.db.models import F
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .api_support import action_error
from ..acp import AcpUnavailable, create_project_run, create_run
from ..architect_checks import checks_plan_context, checks_snapshot, investigation_prompt, proposal_checks
from ..forms import ArchitectRefinementForm, RecommendationForm, StageForm
from ..models import AcpEndpoint, AgentRun, Approval, ArchitectCheck, ArchitectCheckDecision, ArchitectInvestigation, Task
from ..recommendations import architect_plan, final_agent_report, structured_architect_plan


def current_architect_proposal(task):
    run = task.runs.first()
    if (
            task.approval_state != Task.ApprovalState.SCOPE_APPROVED or task.stage != Task.Stage.ARCHITECT
            or task.status != Task.Status.READY or task.finished
            or not run or run.stage != Task.Stage.ARCHITECT or run.status != AgentRun.Status.COMPLETED
            or run.task_version != task.version or run.work_cycle != task.work_cycle
    ):
        return None
    report = final_agent_report(list(run.events.all()))["text"]
    plan = architect_plan(report)
    if not plan:
        return None
    structured = structured_architect_plan(report)
    checks = proposal_checks(run) if structured is not None else []
    digest_input = report + ("\n" + checks_snapshot(checks) if structured is not None else "")
    return {
        "run": run, "plan": plan, "structured": structured, "checks": checks,
        "hash": hashlib.sha256(digest_input.encode("utf-8")).hexdigest(),
    }


def proposal_matches(task, proposal, form):
    return bool(
        proposal and task.version == form.cleaned_data["version"]
        and task.stage_version == form.cleaned_data["stage_version"]
        and proposal["run"].pk == form.cleaned_data["run_id"]
        and hmac.compare_digest(proposal["hash"], form.cleaned_data["report_hash"])
    )


def lock_investigation_runs(task):
    if connection.vendor == "sqlite":
        Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
    ids = ArchitectInvestigation.objects.filter(proposal_check__run__task=task).values_list("run_id", flat=True)
    list(AgentRun.objects.select_for_update().filter(pk__in=ids).order_by("pk"))


@require_GET
def architect_check_detail(request, task_id, check_id):
    check_record = get_object_or_404(
        ArchitectCheck.objects.select_related("run__task"), pk=check_id, run__task_id=task_id,
    )
    task = check_record.run.task
    proposal = current_architect_proposal(task)
    current = bool(proposal and proposal["run"].pk == check_record.run_id)
    checks = proposal["checks"] if current else proposal_checks(check_record.run)
    check = next((item for item in checks if item["id"] == check_id), None)
    if check is None:
        raise Http404("Architect check not found.")
    form = RecommendationForm(initial={
        "version": task.version, "stage_version": task.stage_version,
        "run_id": proposal["run"].pk, "report_hash": proposal["hash"],
    }) if current else None
    return render(request, "tasks/architect_check_detail.html", {
        "task": task, "check": check, "architect_run": check_record.run,
        "architect_form": form, "checks_read_only": not current,
        "should_poll": any(item["status"] in AgentRun.ACTIVE for item in check["investigations"]),
    })


@require_POST
def refine_plan(request, task_id):
    form = StageForm(request.POST)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if (
                not form.is_valid() or task.is_stale(form.cleaned_data["version"], form.cleaned_data["stage_version"])
                or task.approval_state != Task.ApprovalState.SCOPE_APPROVED or task.stage != Task.Stage.ARCHITECT
                or task.status != Task.Status.READY or task.finished
        ):
            return render(request, "tasks/error.html", {"message": "Approve the current request and reload before generating a plan."}, status=409)
        if current_architect_proposal(task):
            return render(request, "tasks/error.html", {"message": "A proposed plan is awaiting your decision. Use Refine and provide feedback instead."}, status=409)
        try:
            run = create_run(
                task, stage=Task.Stage.ARCHITECT, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
            )
        except AcpUnavailable as error:
            return render(request, "tasks/error.html", {"message": str(error)}, status=409)
        if task.automatic_pause_reason:
            Task.objects.filter(pk=task.pk).update(automatic_pause_reason="", updated_at=timezone.now())
    from ..automation import _launch

    _launch(run)
    return redirect("task_detail", task_id=task_id)


@require_POST
def use_architect_plan(request, task_id, *, actor="human"):
    form = RecommendationForm(request.POST)
    if not form.is_valid():
        return action_error(request, "Invalid proposed plan.", 400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        lock_investigation_runs(task)
        proposal = current_architect_proposal(task)
        if not proposal_matches(task, proposal, form):
            return action_error(request, "The proposed plan is no longer current. Reload first.", 409)
        context = checks_plan_context(proposal["checks"])
        approved_plan = proposal["plan"] + (f"\n\n{context}" if context else "")
        next_stage = Task.Stage.BREAKDOWN if task.kind == Task.Kind.EPIC else Task.Stage.DEVELOPER
        changed = Task.objects.filter(
            pk=task.pk, approval_state=Task.ApprovalState.SCOPE_APPROVED, stage=Task.Stage.ARCHITECT,
            version=task.version, stage_version=task.stage_version,
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            plan=approved_plan, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=next_stage,
            version=F("version") + 1, stage_version=F("stage_version") + 1,
            automatic_pause_reason="", updated_at=timezone.now(),
        )
        if not changed:
            return action_error(request, "The task changed or a run needs attention. Reload first.", 409)
        who = "MCP agent" if actor == "mcp" else "Human"
        Approval.objects.create(
            task=task, kind=Approval.Kind.PLAN,
            content=f"{who} accepted Architect run #{proposal['run'].pk}.\n\nRequest: {task.title}\n\n{task.request}\n\nPlan:\n{approved_plan}",
        )
    from ..automation import continue_automatic_task

    continue_automatic_task(task.pk)
    messages.success(request, "Plan accepted and approved.")
    return redirect("task_detail", task_id=task_id)


@require_POST
def refine_architect_plan(request, task_id):
    form = ArchitectRefinementForm(request.POST)
    if not form.is_valid():
        from .detail import task_detail

        response = task_detail(request, task_id, architect_refinement_form=form)
        response.status_code = 400
        return response
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        lock_investigation_runs(task)
        proposal = current_architect_proposal(task)
        if not proposal_matches(task, proposal, form):
            return render(request, "tasks/error.html", {"message": "The proposed plan changed. Reload before refining."}, status=409)
        note = f"Human requested refinement of Architect run #{proposal['run'].pk}:\n{form.cleaned_data['feedback']}"
        checks_context = checks_plan_context(proposal["checks"])
        if checks_context:
            note += f"\n\n{checks_context}"
        try:
            run = create_run(
                task, stage=Task.Stage.ARCHITECT, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=proposal["plan"], context_snapshot=note,
            )
        except AcpUnavailable as error:
            form.add_error(None, str(error))
            from .detail import task_detail

            response = task_detail(request, task_id, architect_refinement_form=form)
            response.status_code = 409
            return response
        task.stage_version += 1
        task.automatic_pause_reason = ""
        task.updated_at = timezone.now()
        task.save(update_fields=["stage_version", "automatic_pause_reason", "updated_at"])
        Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=note)
    from ..automation import _launch

    _launch(run)
    messages.success(request, "Refinement requested. Inspect the Architect run for progress or errors.")
    return redirect("task_detail", task_id=task_id)


@require_POST
def update_architect_check(request, task_id, check_id):
    form = RecommendationForm(request.POST)
    note = request.POST.get("note", "").strip()
    action = request.POST.get("action", "")
    if not form.is_valid() or action not in ("note", "resolve", "reopen") or not note or len(note) > 20000:
        return action_error(request, "Provide a note of 1–20000 characters and a valid check action.", 400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        lock_investigation_runs(task)
        proposal = current_architect_proposal(task)
        if not proposal_matches(task, proposal, form):
            return action_error(request, "The proposed plan or its checks changed. Reload first.", 409)
        check = get_object_or_404(ArchitectCheck.objects.select_for_update(), pk=check_id, run=proposal["run"])
        if action == "resolve":
            check.resolved = True
        elif action == "reopen":
            check.resolved = False
        check.save(update_fields=["resolved"])
        ArchitectCheckDecision.objects.create(proposal_check=check, note=note, action=action, resolved=check.resolved)
        Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version") + 1, updated_at=timezone.now())
    return redirect("architect_check_detail", task_id=task_id, check_id=check_id)


@require_POST
def investigate_architect_check(request, task_id, check_id):
    form = RecommendationForm(request.POST)
    direction = request.POST.get("direction", "").strip()
    if not form.is_valid() or len(direction) > 20000:
        return action_error(request, "Invalid investigation request.", 400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        lock_investigation_runs(task)
        proposal = current_architect_proposal(task)
        if not proposal_matches(task, proposal, form):
            return action_error(request, "The proposed plan or its checks changed. Reload first.", 409)
        check = get_object_or_404(ArchitectCheck.objects.select_for_update(), pk=check_id, run=proposal["run"])
        if check.investigations.filter(run__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
            return action_error(request, "This check already has an active or interrupted investigation.", 409)
        endpoint = None
        if task.acp_selection == Task.AcpSelection.EXPLICIT:
            endpoint = AcpEndpoint.objects.filter(pk=task.selected_acp_endpoint_id, enabled=True).first()
            if not endpoint:
                return action_error(request, "The selected ACP is unavailable.", 409)
        try:
            run = create_project_run(f"Investigate Architect check: {check.title}", endpoint)
        except AcpUnavailable as error:
            return action_error(request, str(error), 409)
        run.initial_prompt = investigation_prompt(task, proposal, check, direction)
        run.save(update_fields=["initial_prompt"])
        ArchitectInvestigation.objects.create(proposal_check=check, run=run, direction=direction)
        Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version") + 1, updated_at=timezone.now())
    from ..agent_scheduler import wake_scheduler
    wake_scheduler()
    return redirect("architect_check_detail", task_id=task_id, check_id=check_id)


@require_POST
def abandon_architect_plan(request, task_id):
    form = RecommendationForm(request.POST)
    if not form.is_valid():
        return render(request, "tasks/error.html", {"message": "Invalid abandonment request."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        lock_investigation_runs(task)
        proposal = current_architect_proposal(task)
        if not proposal_matches(task, proposal, form):
            return render(request, "tasks/error.html", {"message": "The proposed plan changed. Reload before abandoning."}, status=409)
        changed = Task.objects.filter(
            pk=task.pk, version=task.version, stage_version=task.stage_version,
        ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            status=Task.Status.ABANDONED, automatic_pause_reason="",
            stage_version=F("stage_version") + 1, updated_at=timezone.now(),
        )
        if not changed:
            return render(request, "tasks/error.html", {"message": "The task changed or a run needs attention. Reload first."}, status=409)
        Approval.objects.create(
            task=task, kind=Approval.Kind.STAGE,
            content=f"Human abandoned the task after reviewing Architect run #{proposal['run'].pk}.",
        )
    messages.success(request, "Task marked Abandoned.")
    return redirect("task_detail", task_id=task_id)
