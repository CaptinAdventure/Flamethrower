from django.db.models import Q

from .models import AgentRun, Task, TaskLink

TERMINAL = (Task.Status.DONE, Task.Status.ABANDONED)


def epic_gate_ready(task):
    return bool(
        task.children.exists() and not task.children.exclude(status__in=TERMINAL).exists()
        and not blockers(task).exists()
    )


def blockers(task):
    return Task.objects.filter(
        outgoing_links__target=task, outgoing_links__link_type__is_dependency=True,
    ).exclude(status__in=TERMINAL).distinct()


def has_running_dependents(task):
    unsafe_statuses = (*AgentRun.EXECUTING, AgentRun.Status.INTERRUPTED)
    return task.outgoing_links.filter(link_type__is_dependency=True).filter(
        Q(target__runs__status__in=unsafe_statuses)
        | Q(target__kind=Task.Kind.EPIC, target__children__runs__status__in=unsafe_statuses)
    ).exists()


def execution_block_reason(task):
    parent_blocked = []
    if task.parent_id:
        parent = Task.objects.get(pk=task.parent_id)
        if parent.kind == Task.Kind.EPIC and (
                parent.approval_state != Task.ApprovalState.PLAN_APPROVED or parent.stage != Task.Stage.IMPLEMENTATION
                or parent.status != Task.Status.READY or parent.automatic_pause_reason or parent.manual_paused
        ):
            return f"Epic #{parent.pk} is not ready for child work."
        if parent.kind == Task.Kind.EPIC:
            parent_blocked = list(blockers(parent).order_by("pk").values_list("pk", flat=True))
    blocked = list(blockers(task).order_by("pk").values_list("pk", flat=True))
    blocked = sorted(set(blocked + parent_blocked))
    if blocked:
        return "Waiting for prerequisites: " + ", ".join(f"#{pk}" for pk in blocked)
    return ""


def wake_dependents(task_id):
    from .automation import continue_automatic_task

    task = Task.objects.filter(pk=task_id).first()
    if not task:
        return
    ids = list(TaskLink.objects.filter(
        source_id=task_id, link_type__is_dependency=True,
    ).values_list("target_id", flat=True))
    if task.parent_id:
        ids.append(task.parent_id)
    for pk in set(ids):
        dependent = Task.objects.filter(pk=pk).first()
        if dependent and dependent.kind == Task.Kind.EPIC and dependent.stage == Task.Stage.IMPLEMENTATION:
            wake_epic_children(pk)
        elif dependent:
            continue_automatic_task(pk)


def wake_epic_children(epic_id):
    from .automation import continue_automatic_task

    for pk in Task.objects.filter(parent_id=epic_id).exclude(status__in=TERMINAL).values_list("pk", flat=True):
        continue_automatic_task(pk)
    continue_automatic_task(epic_id)


def wake_task(task_id):
    from .automation import continue_automatic_task

    task = Task.objects.filter(pk=task_id).first()
    if task and task.kind == Task.Kind.EPIC and task.stage == Task.Stage.IMPLEMENTATION:
        wake_epic_children(task_id)
    elif task:
        continue_automatic_task(task_id)
