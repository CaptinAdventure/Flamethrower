import hashlib
from urllib.parse import urlencode
from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from ..forms import QuickTaskForm
from ..models import AgentQuestion, AgentRun, PermissionRequest, Task
from ..search import search_tasks

CLOSED_STATUSES = (Task.Status.DONE, Task.Status.ABANDONED)
SORT_COLUMNS = {
    "id": lambda task: task.pk,
    "title": lambda task: task.title.casefold(),
    "kind": lambda task: task.get_kind_display().casefold(),
    "stage": lambda task: task.get_stage_display().casefold(),
    "status": lambda task: task.get_status_display().casefold(),
}


def mark_executing(tasks):
    tasks = list(tasks)
    ids = {task.pk for task in tasks}
    executing = set()
    if ids:
        runs = AgentRun.objects.filter(
            Q(task_id__in=ids) | Q(task__parent_id__in=ids), status__in=AgentRun.EXECUTING,
        ).values_list("task_id", "task__parent_id")
        for task_id, parent_id in runs:
            executing.update((task_id, parent_id))
    for task in tasks:
        task.has_executing_run = task.pk in executing


def child_runs_prefetch():
    """Prefetch a child's runs with the pending prompts that child_attention inspects."""
    return Prefetch("runs", queryset=AgentRun.objects.only("id", "task_id", "status", "cancel_requested").prefetch_related(
        Prefetch("permissions", queryset=PermissionRequest.objects.filter(resolved=False).only("id", "run_id"), to_attr="pending_permissions"),
        Prefetch("questions", queryset=AgentQuestion.objects.filter(outcome=AgentQuestion.Outcome.PENDING).only("id", "run_id"), to_attr="pending_questions"),
    ))


def child_attention(child):
    runs = list(child.runs.all())
    run = next(iter(runs), None)
    if any(item.status == AgentRun.Status.INTERRUPTED for item in runs):
        return "Inspect interruption"
    if run and run.status in AgentRun.ACTIVE and not run.cancel_requested:
        if run.pending_questions or run.status == AgentRun.Status.WAITING_ANSWER:
            return "Answer required"
        if run.pending_permissions or run.status == AgentRun.Status.WAITING:
            return "Permission required"
    if child.status in (Task.Status.DONE, Task.Status.ABANDONED):
        return ""
    if child.status == Task.Status.NON_ACCEPTED:
        return "Accept task"
    if child.status == Task.Status.BLOCKED:
        return "Blocked"
    if child.manual_paused or child.automatic_pause_reason:
        return "Workflow paused"
    return ""


def task_list(request, *, quick_form=None, status=200):
    search_query = request.GET.get("q", "").strip()
    sort_column = request.GET.get("sort", "")
    if sort_column not in SORT_COLUMNS:
        sort_column = ""
    sort_direction = "desc" if sort_column and request.GET.get("direction") == "desc" else "asc"
    tasks = (search_tasks(search_query) if search_query else Task.objects.all()).filter(parent__isnull=True)
    items = []
    children = Task.objects.only("id", "parent_id", "status", "manual_paused", "automatic_pause_reason").order_by("pk").prefetch_related(
        child_runs_prefetch(),
    )
    for task in tasks.order_by("priority", "pk").prefetch_related(
            "runs", "gate_decisions", Prefetch("children", queryset=children),
    ):
        run = next(iter(task.runs.all()), None)
        run_status = ""
        if run and (
                run.status in (*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)
                or (run.stage == task.stage and run.task_version == task.version and run.work_cycle == task.work_cycle)
        ):
            run_status = "Cancellation requested" if run.cancel_requested and run.status in AgentRun.ACTIVE else run.get_status_display()
        if run and run.cancel_requested and run.status in AgentRun.ACTIVE:
            attention = ""
        elif run and run.status == AgentRun.Status.WAITING:
            attention = "Permission required"
        elif run and run.status == AgentRun.Status.WAITING_ANSWER:
            attention = "Answer required"
        elif run and run.status == AgentRun.Status.INTERRUPTED:
            attention = "Inspect interruption"
        elif task.manual_paused and not task.finished:
            attention = "Workflow paused"
        elif run and run.status in AgentRun.ACTIVE:
            attention = ""
        elif task.status == Task.Status.NON_ACCEPTED:
            attention = "Accept task"
        elif task.status == Task.Status.BLOCKED:
            attention = "Blocked"
        elif task.status == Task.Status.ABANDONED:
            attention = ""
        elif task.stage == Task.Stage.DRAFT:
            attention = "Approve request"
        elif task.stage == Task.Stage.ARCHITECT:
            if task.approval_state == Task.ApprovalState.DRAFT:
                attention = "Approve request"
            else:
                attention = "Approve plan" if task.plan.strip() else "Prepare plan"
        elif task.stage == Task.Stage.BREAKDOWN:
            attention = "Review breakdown" if run and run.status == AgentRun.Status.COMPLETED else "Prepare breakdown"
        elif task.stage == Task.Stage.IMPLEMENTATION:
            from ..dependencies import blockers

            attention = "Waiting for prerequisites" if blockers(task).exists() else ""
        elif task.stage == Task.Stage.DEVELOPER:
            from ..dependencies import execution_block_reason

            if execution_block_reason(task):
                attention = "Waiting for prerequisites"
            elif run and run.stage == Task.Stage.DEVELOPER and run.status == AgentRun.Status.COMPLETED and run.task_version == task.version and run.work_cycle == task.work_cycle:
                attention = "Inspect development"
            else:
                attention = "Start development"
        elif task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
            decision = next((
                item for item in task.gate_decisions.all()
                if item.stage == task.stage and item.task_version == task.version and item.work_cycle == task.work_cycle
            ), None)
            if decision:
                attention = "Review recorded result"
            elif run and run.status == AgentRun.Status.COMPLETED and run.stage == task.stage and run.task_version == task.version and run.work_cycle == task.work_cycle:
                attention = "Review agent report"
            else:
                attention = "Record gate result"
        else:
            attention = ""
        children_needing_attention = [
            {"task": child, "reason": reason}
            for child in task.children.all() if (reason := child_attention(child))
        ]
        items.append({
            "task": task, "attention": attention, "run_status": run_status,
            "children_needing_attention": children_needing_attention,
        })
    mark_executing(item["task"] for item in items)
    order_token = priority_order_token([item["task"] for item in items]) if not search_query else ""
    if sort_column:
        items.sort(key=lambda item: SORT_COLUMNS[sort_column](item["task"]), reverse=sort_direction == "desc")
    sort_headers = {}
    for column in SORT_COLUMNS:
        direction = "desc" if column == sort_column and sort_direction == "asc" else "asc"
        params = {"sort": column, "direction": direction}
        if search_query:
            params["q"] = search_query
        sort_headers[column] = {
            "url": f"?{urlencode(params)}",
            "active": column == sort_column,
            "direction": "ascending" if sort_direction == "asc" else "descending",
        }
    reset_params = f"?{urlencode({'q': search_query})}" if search_query else ""
    return render(request, "tasks/list.html", {
        "items": items,
        "draft_items": [item for item in items if item["task"].status == Task.Status.NON_ACCEPTED],
        "active_items": [
            item for item in items
            if item["task"].status not in (*CLOSED_STATUSES, Task.Status.NON_ACCEPTED)
        ],
        "closed_items": [item for item in items if item["task"].status in CLOSED_STATUSES],
        "order_token": order_token,
        "allow_reorder": not search_query and not sort_column,
        "sort_column": sort_column,
        "sort_headers": sort_headers,
        "priority_url": f"{request.path}{reset_params}",
        "project_path": settings.PROJECT_PATH,
        "search_query": search_query,
        "quick_form": quick_form if quick_form is not None else QuickTaskForm(),
    }, status=status)


def priority_order_token(tasks):
    value = ",".join(f"{task.pk}:{task.priority}:{task.status}" for task in tasks)
    return hashlib.sha256(value.encode()).hexdigest()


@require_POST
def reorder_task(request, task_id):
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.parent_id:
            return render(request, "tasks/error.html", {"message": "Only top-level tasks can be reordered here."}, status=400)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task.pk).update(priority=F("priority"))
        all_tasks = list(Task.objects.select_for_update().order_by("priority", "pk"))
        top_level = [item for item in all_tasks if item.parent_id is None]
        if priority_order_token(top_level) != request.POST.get("order_token", ""):
            return render(request, "tasks/error.html", {"message": "The task order changed. Reload before reordering."}, status=409)
        if task.status in CLOSED_STATUSES:
            return render(request, "tasks/error.html", {"message": "Finished or abandoned tasks cannot be reordered here."}, status=400)
        is_draft = task.status == Task.Status.NON_ACCEPTED

        def in_same_section(item):
            if is_draft:
                return item.status == Task.Status.NON_ACCEPTED
            return item.status not in (*CLOSED_STATUSES, Task.Status.NON_ACCEPTED)

        slots = [
            index for index, item in enumerate(all_tasks)
            if item.parent_id is None and in_same_section(item)
        ]
        ordered = [all_tasks[index] for index in slots]
        index = next(i for i, item in enumerate(ordered) if item.pk == task.pk)
        direction = request.POST.get("direction")
        if direction in ("up", "down"):
            new_index = index + (-1 if direction == "up" else 1)
            if not 0 <= new_index < len(ordered):
                return render(request, "tasks/error.html", {"message": "The task is already at the edge of the list."}, status=400)
            ordered.insert(new_index, ordered.pop(index))
        elif direction in ("before", "after"):
            try:
                target_id = int(request.POST.get("target", ""))
            except ValueError:
                return render(request, "tasks/error.html", {"message": "Invalid priority target."}, status=400)
            if target_id == task.pk or not any(item.pk == target_id for item in ordered):
                return render(request, "tasks/error.html", {"message": "The target must be another task in the same section."}, status=400)
            moved = ordered.pop(index)
            target_index = next(i for i, item in enumerate(ordered) if item.pk == target_id)
            ordered.insert(target_index + (direction == "after"), moved)
        else:
            return render(request, "tasks/error.html", {"message": "Invalid priority direction."}, status=400)
        for index, item in zip(slots, ordered):
            all_tasks[index] = item
        for priority, item in enumerate(all_tasks, 1):
            item.priority = priority
        Task.objects.bulk_update(all_tasks, ["priority"])
    return redirect("task_list")
