import hashlib
import json

from django.contrib import messages
from django.core import signing
from django.db import OperationalError, connection, transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from ..db import is_sqlite_busy
from ..models import AgentRun, ArchitectInvestigation, Task, TaskLink

DELETE_SALT = "task-deletion"


def deletion_preview(task, *, lock=False):
    parent = None
    if task.parent_id:
        parents = Task.objects.filter(pk=task.parent_id)
        if lock:
            parents = parents.select_for_update()
        parent = parents.get()
    levels = [[task]]
    seen = {task.pk}
    while levels[-1]:
        children = Task.objects.filter(parent_id__in=[item.pk for item in levels[-1]]).exclude(pk__in=seen).order_by("pk")
        if lock:
            children = children.select_for_update()
        children = list(children)
        if not children:
            break
        levels.append(children)
        seen.update(child.pk for child in children)

    tasks = [item for level in levels for item in level]
    ids = {item.pk for item in tasks}
    links = list(TaskLink.objects.filter(Q(source_id__in=ids) | Q(target_id__in=ids)).order_by("pk").values_list(
        "pk", "source_id", "target_id", "link_type_id", "link_type__is_dependency",
    ))
    external_ids = {endpoint for _, source, target, _, _ in links for endpoint in (source, target)} - ids
    linked_tasks = list(Task.objects.filter(pk__in=external_ids).order_by("pk").values("pk", "title"))
    investigations = list(ArchitectInvestigation.objects.filter(
        Q(proposal_check__run__task_id__in=ids) | Q(run__task_id__in=ids),
    ).order_by("pk").values_list("pk", "run_id", "run__task_id"))
    investigation_run_ids = [run_id for _, run_id, _ in investigations]
    parent_run_filter = Q(pk__in=[])
    if parent and parent.kind == Task.Kind.EPIC:
        parent_investigation_ids = list(ArchitectInvestigation.objects.filter(
            proposal_check__run__task_id=parent.pk,
        ).values_list("run_id", flat=True))
        parent_run_filter = Q(task_id=parent.pk) | Q(pk__in=parent_investigation_ids)
    runs = AgentRun.objects.filter(Q(task_id__in=ids) | Q(pk__in=investigation_run_ids) | parent_run_filter).order_by("pk")
    if lock:
        runs = runs.select_for_update()
    runs = list(runs)
    snapshot = {
        "tasks": [(item.pk, item.parent_id, item.title, item.version, item.stage_version, item.status, item.stage) for item in tasks],
        "links": links,
        "linked_tasks": linked_tasks,
        "parent": (parent.pk, parent.version, parent.stage_version, parent.status, parent.stage) if parent else None,
        "investigations": investigations,
        "runs": [(run.pk, run.status) for run in runs],
    }
    digest = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {
        "levels": levels,
        "tasks": tasks,
        "ids": ids,
        "links": links,
        "linked_tasks": linked_tasks,
        "parent": parent,
        "investigations": investigations,
        "runs": runs,
        "digest": digest,
        "blocked_runs": [run for run in runs if run.status in (*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)],
    }


@require_http_methods(["GET", "POST"])
def delete_task(request, task_id):
    if request.method == "GET":
        task = get_object_or_404(Task, pk=task_id)
        preview = deletion_preview(task)
        return render(request, "tasks/task_delete.html", {
            "task": task,
            "preview": preview,
            "token": signing.dumps({"task_id": task.pk, "digest": preview["digest"]}, salt=DELETE_SALT),
        })

    if request.POST.get("confirmation") != "DELETE":
        return render(request, "tasks/error.html", {"message": "Type DELETE to confirm task deletion."}, status=400)
    try:
        token = signing.loads(request.POST.get("token", ""), salt=DELETE_SALT, max_age=900)
    except signing.BadSignature:
        return render(request, "tasks/error.html", {"message": "The deletion preview expired or is invalid. Preview it again."}, status=400)
    if not isinstance(token, dict) or token.get("task_id") != task_id:
        return render(request, "tasks/error.html", {"message": "The deletion preview is invalid. Preview it again."}, status=400)

    try:
        with transaction.atomic():
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=task_id).update(priority=F("priority"))
            task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
            preview = deletion_preview(task, lock=True)
            if preview["blocked_runs"]:
                return render(request, "tasks/error.html", {
                    "message": "Finish or cancel active runs and acknowledge interrupted runs for these tasks and their parent epic before deleting.",
                }, status=409)
            if token.get("digest") != preview["digest"]:
                return render(request, "tasks/error.html", {
                    "message": "The tasks, links, or runs changed. Preview the deletion again.",
                }, status=409)
            ids = preview["ids"]
            if any(run_task_id is not None and run_task_id not in ids for _, _, run_task_id in preview["investigations"]):
                return render(request, "tasks/error.html", {
                    "message": "An investigation belongs to another task and cannot be deleted here.",
                }, status=409)
            dependent_ids = {
                target for _, source, target, _, dependency in preview["links"]
                if dependency and source in ids and target not in ids
            }
            parent = preview["parent"]
            if parent:
                Task.objects.filter(pk=parent.pk).update(stage_version=F("stage_version") + 1, updated_at=timezone.now())
                if parent.kind == Task.Kind.EPIC and parent.stage == Task.Stage.IMPLEMENTATION:
                    dependent_ids.add(parent.pk)
            investigation_ids = [pk for pk, _, _ in preview["investigations"]]
            project_run_ids = [run_id for _, run_id, run_task_id in preview["investigations"] if run_task_id is None]
            ArchitectInvestigation.objects.filter(pk__in=investigation_ids).delete()
            AgentRun.objects.filter(pk__in=project_run_ids, task__isnull=True).delete()
            for level in reversed(preview["levels"]):
                Task.objects.filter(pk__in=[item.pk for item in level]).delete()

            from ..dependencies import wake_task

            for dependent_id in dependent_ids:
                transaction.on_commit(lambda pk=dependent_id: wake_task(pk))
    except OperationalError as error:
        if not is_sqlite_busy(error):
            raise
        return render(request, "tasks/error.html", {"message": "The database is busy. No tasks were deleted; try again."}, status=503)
    messages.success(request, "Task and its descendants were deleted.")
    return redirect("task_list")
