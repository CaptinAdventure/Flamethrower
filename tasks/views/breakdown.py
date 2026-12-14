import json
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from ..acp import AcpUnavailable, create_run
from ..breakdown import EPIC_CHILD_REVISION_PAUSE, accept_breakdown, parse_breakdown, scope_changed, task_guidance, unique_object
from ..models import AgentRun, Approval, Task
from ..recommendations import final_agent_report


def current_breakdown(task):
    run = task.runs.first()
    if not (
            task.kind == Task.Kind.EPIC and task.stage == Task.Stage.BREAKDOWN
            and run and run.stage == Task.Stage.BREAKDOWN and run.status == AgentRun.Status.COMPLETED
            and run.task_version == task.version and run.work_cycle == task.work_cycle
    ):
        return None
    data, error = parse_breakdown(final_agent_report(list(run.events.all()))["text"])
    if error:
        return None
    labels = {item["key"]: f'{item["title"]} ({item["key"]})' for item in data["tasks"]}
    existing_ids = {
        int(value[1:]) for link in data["links"] for value in (link["source"], link["target"])
        if value.startswith("#")
    }
    labels.update({
        f"#{pk}": f"#{pk} {title}" for pk, title in Task.objects.filter(pk__in=existing_ids).values_list("pk", "title")
    })
    children = {child.pk: child for child in task.children.all()}
    tasks = []
    for item in data["tasks"]:
        child = children.get(item.get("existing_id"))
        changed = child is not None and scope_changed(child, item)
        tasks.append({
            **item, "existing_child": child, "scope_changed": changed,
            "original_guidance": task_guidance(child) if child else "",
        })
        if changed and child.status == Task.Status.DONE:
            label = f'Follow-up to #{child.pk}: {item["title"]}'
            labels[item["key"]] = label
            labels[f"#{child.pk}"] = label
    links = [{
        **link, "source_label": labels.get(link["source"], link["source"]),
        "target_label": labels.get(link["target"], link["target"]),
    } for link in data["links"]]
    return {"run": run, "data": data, "tasks": tasks, "links": links, "text": json.dumps(data, ensure_ascii=False, indent=2)}


def submitted_breakdown(request, task):
    """Return the current proposal if the form was rendered for it, otherwise None."""
    proposal = current_breakdown(task)
    if (
            not proposal or request.POST.get("run_id") != str(proposal["run"].pk)
            or task.is_stale(request.POST.get("version"), request.POST.get("stage_version"))
    ):
        return None
    return proposal


@require_POST
def approve_breakdown(request, task_id):
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        proposal = submitted_breakdown(request, task)
        if not proposal:
            return render(request, "tasks/error.html", {"message": "The breakdown changed. Reload before approving."}, status=409)
        try:
            mode = request.POST.get("approval_mode", "json")
            if mode == "details":
                data = proposal["data"]
                for index, item in enumerate(data["tasks"]):
                    for field in ("title", "request", "plan"):
                        value = request.POST.get(f"task_{index}_{field}")
                        if value is None:
                            raise ValueError("A task field is missing. Reload the breakdown before approving.")
                        item[field] = value
            elif mode == "json":
                data = json.loads(request.POST.get("breakdown", ""), object_pairs_hook=unique_object)
            else:
                raise ValueError("Invalid breakdown approval mode.")
            accept_breakdown(task, data, proposal["run"])
        except (ValueError, RecursionError, ValidationError) as error:
            return render(request, "tasks/error.html", {"message": f"Invalid breakdown: {error}"}, status=400)
        from ..dependencies import wake_epic_children

        transaction.on_commit(lambda: wake_epic_children(task_id))
    return redirect("task_detail", task_id=task_id)


@require_POST
def refine_breakdown(request, task_id):
    feedback = request.POST.get("feedback", "").strip()
    if not feedback or len(feedback) > 20000:
        return render(request, "tasks/error.html", {"message": "Provide feedback of 1–20000 characters."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        proposal = submitted_breakdown(request, task)
        if not proposal:
            return render(request, "tasks/error.html", {"message": "The breakdown changed. Reload before refining."}, status=409)
        try:
            run = create_run(
                task, stage=Task.Stage.BREAKDOWN, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
                context_snapshot=f"Previous proposal:\n{proposal['text']}\n\nHuman feedback:\n{feedback}",
            )
        except AcpUnavailable as error:
            return render(request, "tasks/error.html", {"message": str(error)}, status=409)
        task.stage_version += 1
        task.save(update_fields=["stage_version", "updated_at"])
    from ..automation import _launch

    _launch(run)
    return redirect("task_detail", task_id=task_id)


@require_POST
def reconcile_breakdown(request, task_id):
    feedback = request.POST.get("feedback", "").strip()
    if not feedback or len(feedback) > 20000:
        return render(request, "tasks/error.html", {"message": "Provide reconciliation guidance of 1–20000 characters."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
        if (
                task.kind != Task.Kind.EPIC or task.approval_state != Task.ApprovalState.PLAN_APPROVED
                or task.stage not in (Task.Stage.IMPLEMENTATION, Task.Stage.TESTING, Task.Stage.REVIEW)
                or task.status != Task.Status.READY or task.finished
                or task.is_stale(request.POST.get("version"), request.POST.get("stage_version"))
                or task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
                or task.children.filter(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
        ):
            return render(request, "tasks/error.html", {"message": "Stop and resolve epic and child runs, then reload before reconciling."}, status=409)
        task.stage = Task.Stage.BREAKDOWN
        task.stage_version += 1
        task.work_cycle += 1
        task.automatic_pause_reason = ""
        task.save(update_fields=["stage", "stage_version", "work_cycle", "automatic_pause_reason", "updated_at"])
        try:
            run = create_run(
                task, stage=Task.Stage.BREAKDOWN, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
                context_snapshot=f"Human requested reconciliation:\n{feedback}",
            )
        except AcpUnavailable as error:
            transaction.set_rollback(True)
            return render(request, "tasks/error.html", {"message": str(error)}, status=409)
    from ..automation import _launch

    _launch(run)
    return redirect("task_detail", task_id=task_id)


@require_POST
def revise_plan(request, task_id):
    feedback = request.POST.get("feedback", "").strip()
    if len(feedback) > 20000:
        return render(request, "tasks/error.html", {"message": "Revision guidance must be at most 20000 characters."}, status=400)
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
        if (
                task.kind != Task.Kind.EPIC or task.approval_state != Task.ApprovalState.PLAN_APPROVED
                or task.stage not in (Task.Stage.BREAKDOWN, Task.Stage.IMPLEMENTATION, Task.Stage.TESTING, Task.Stage.REVIEW)
                or task.status != Task.Status.READY or task.finished
                or task.is_stale(request.POST.get("version"), request.POST.get("stage_version"))
                or task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
                or task.children.filter(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
        ):
            return render(request, "tasks/error.html", {"message": "Stop and resolve epic and child runs, then reload before revising the plan."}, status=409)
        task.approval_state = Task.ApprovalState.SCOPE_APPROVED
        task.stage = Task.Stage.ARCHITECT
        task.version += 1
        task.stage_version += 1
        task.work_cycle += 1
        task.automatic_pause_reason = ""
        task.automatic_gate_returns = {}
        task.save(update_fields=[
            "approval_state", "stage", "version", "stage_version", "work_cycle",
            "automatic_pause_reason", "automatic_gate_returns", "updated_at",
        ])
        task.children.exclude(status__in=(Task.Status.DONE, Task.Status.ABANDONED)).update(
            automatic_pause_reason=EPIC_CHILD_REVISION_PAUSE,
        )
        Approval.objects.create(task=task, kind=Approval.Kind.STAGE, content=(
                "Human reopened the approved plan for revision." + (f"\n\n{feedback}" if feedback else "")
        ))
        run = None
        if feedback:
            try:
                run = create_run(
                    task, stage=Task.Stage.ARCHITECT, task_version=task.version, work_cycle=task.work_cycle,
                    request_snapshot=f"{task.title}\n\n{task.request}", plan_snapshot=task.plan,
                    context_snapshot=f"Human requested a revision of the approved plan:\n{feedback}",
                )
            except AcpUnavailable as error:
                transaction.set_rollback(True)
                return render(request, "tasks/error.html", {"message": str(error)}, status=409)
    if run:
        from ..automation import _launch

        _launch(run)
    return redirect("task_detail", task_id=task_id)
