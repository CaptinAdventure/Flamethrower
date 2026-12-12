import json
import re
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import AgentQuestion, AgentRun, ArchitectCheck, DeferredTask, LinkType, RunEvent, Task, TaskLink
from .recommendations import final_agent_report, structured_architect_plan

START = "FLAMETHROWER_DEFERRED_TASKS"
END = "END_FLAMETHROWER_DEFERRED_TASKS"
BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_DEFERRED_TASKS\r?\n(.*?)\r?\nEND_FLAMETHROWER_DEFERRED_TASKS"
    r"\s*(?:FLAMETHROWER_GATE_RECOMMENDATION\r?\n.*?\r?\nEND_FLAMETHROWER_GATE_RECOMMENDATION\s*"
    r"|FLAMETHROWER_DEVELOPER_COMPLETE\r?\nEND_FLAMETHROWER_DEVELOPER_COMPLETE\s*)?\Z",
    re.DOTALL,
)


def validate_deferred_task(title, request):
    if not isinstance(title, str) or not isinstance(request, str):
        raise ValueError("Deferred-task titles and requests must be strings.")
    title, request = title.strip(), request.strip()
    if not title or len(title) > 200 or not request or len(request) > 20000:
        raise ValueError("Deferred tasks need a title of 1–200 characters and a request of 1–20000 characters.")
    return title, request


def create_deferred_task(title, request, *, source_task=None, source_run=None, position=None, relationship="related"):
    title, request = validate_deferred_task(title, request)
    if relationship not in ("related", "prerequisite", "follow_up"):
        raise ValueError("Invalid deferred-task relationship.")
    if source_run:
        source_task = source_run.task
    with transaction.atomic():
        task = Task.objects.create(title=title, request=request, status=Task.Status.NON_ACCEPTED)
        DeferredTask.objects.create(source_run=source_run, source_task=source_task, task=task, position=position)
        if source_task:
            link_type = LinkType.objects.get(name="Relates" if relationship == "related" else "Blocks")
            if relationship == "prerequisite":
                source, target = task, source_task
            elif relationship == "follow_up":
                source, target = source_task, task
            else:
                source, target = sorted((source_task, task), key=lambda item: item.pk)
            TaskLink.objects.create(link_type=link_type, source=source, target=target)
    return task


def parse_deferred_tasks(text):
    lines = text.splitlines()
    starts = lines.count(START)
    ends = lines.count(END)
    if not starts and not ends:
        return [], ""
    match = BLOCK.search(text)
    if starts != 1 or ends != 1 or not match:
        return [], "Deferred-task report is malformed or not at the end of the final response."
    try:
        data = json.loads(match.group(1))
    except (ValueError, RecursionError):
        return [], "Deferred-task report contains invalid JSON."
    if not isinstance(data, dict) or set(data) != {"tasks"} or not isinstance(data["tasks"], list):
        return [], "Deferred-task report must contain a tasks array."
    if len(data["tasks"]) > 20:
        return [], "Deferred-task report exceeds the limit of 20 tasks."
    tasks = []
    for item in data["tasks"]:
        if not isinstance(item, dict) or not {"title", "request"} <= set(item) or set(item) - {"title", "request", "relationship"}:
            return [], "Each deferred task must contain a title, request, and optional relationship."
        relationship = item.get("relationship", "related")
        if relationship not in ("related", "prerequisite", "follow_up"):
            return [], "Deferred-task relationship must be related, prerequisite, or follow_up."
        try:
            title, request = validate_deferred_task(item["title"], item["request"])
            tasks.append((title, request, relationship))
        except ValueError as error:
            return [], str(error)
    return tasks, ""


def create_run_deferred_tasks(run, tasks):
    """Create drafts while the caller holds the source run's transactional lock."""
    existing = list(run.deferred_tasks.values_list("position", flat=True))
    if len(existing) + len(tasks) > 20:
        raise ValueError("A run may create at most 20 deferred tasks.")
    position = max((value for value in existing if value is not None), default=-1) + 1
    return [
        create_deferred_task(title, request, source_run=run, position=position + index, relationship=relationship)
        for index, (title, request, relationship) in enumerate(tasks)
    ]


def handle_deferred_block(run_id, text):
    lines = text.splitlines()
    if START not in lines and END not in lines:
        return None
    if text.rstrip().endswith("END_FLAMETHROWER_ARCHITECT_PLAN"):
        return None
    mixed = any(marker in lines for marker in (
        "FLAMETHROWER_QUESTION", "END_FLAMETHROWER_QUESTION",
        "FLAMETHROWER_ARCHITECT_PLAN", "END_FLAMETHROWER_ARCHITECT_PLAN",
        "FLAMETHROWER_ARCHITECT_PLAN_JSON", "END_FLAMETHROWER_ARCHITECT_PLAN_JSON",
    ))
    # Legacy final reports are processed atomically with run completion instead.
    if not mixed and not text.rstrip().endswith(END) and (
            "END_FLAMETHROWER_DEVELOPER_COMPLETE" in lines
            or "END_FLAMETHROWER_GATE_RECOMMENDATION" in lines
    ):
        return None
    tasks, warning = parse_deferred_tasks(text)
    if mixed:
        tasks, warning = [], "Use a separate turn for deferred tasks and a question or Architect plan."
    with transaction.atomic():
        run = AgentRun.objects.select_for_update().get(pk=run_id)
        if run.status != AgentRun.Status.RUNNING or run.cancel_requested or run.task_id is None:
            raise RuntimeError("The run is no longer active; deferred tasks were not processed.")
        task = Task.objects.select_for_update().get(pk=run.task_id)
        if task.stage != run.stage or task.version != run.task_version or task.work_cycle != run.work_cycle or task.finished:
            raise RuntimeError("The run is no longer current; deferred tasks were not processed.")
        if not warning and run.deferred_tasks.count() + len(tasks) > 20:
            warning = "A run may create at most 20 deferred tasks."
        if warning:
            result = {"error": warning}
        else:
            try:
                with transaction.atomic():
                    created = create_run_deferred_tasks(run, tasks)
                result = {"tasks": [
                    {"taskId": item.pk, "relationship": spec[2]} for item, spec in zip(created, tasks)
                ]}
            except ValidationError as error:
                result = {"error": "; ".join(error.messages)}
        response = json.dumps(result, ensure_ascii=False)
        RunEvent.objects.create(run=run, kind="task protocol", content=response)
    return (
        f"Flamethrower deferred-task result:\n{response}\n\n"
        "Drafts and links are saved immediately, but drafts require human approval and dependency links enforce execution order. "
        "They do not complete the approved work. Correct errors or continue using the original question or completion format."
    )


def complete_run(run_id, stop_reason):
    with transaction.atomic():
        changed = AgentRun.objects.filter(
            pk=run_id, status=AgentRun.Status.RUNNING, cancel_requested=False,
        ).exclude(questions__outcome=AgentQuestion.Outcome.PENDING).exclude(
            permissions__resolved=False,
        ).update(status=AgentRun.Status.COMPLETED, stop_reason=stop_reason, finished_at=timezone.now())
        if not changed:
            raise RuntimeError("The run was cancelled or changed before completion; inspect it before continuing.")
        run = AgentRun.objects.select_related("task").get(pk=run_id)
        if run.stage == Task.Stage.ARCHITECT:
            proposal = structured_architect_plan(final_agent_report(list(run.events.all()))["text"])
            if proposal:
                ArchitectCheck.objects.bulk_create([
                    ArchitectCheck(run=run, position=index, **item)
                    for index, item in enumerate(proposal["unverified"])
                ])
            return
        if run.stage == AgentRun.PROJECT:
            from .rabbit_gateway import pending_project_approvals

            pending = pending_project_approvals(run_id)
            if pending:
                raise RuntimeError(f"Project planning has unapproved or unavailable work: {pending}. Inspect it before continuing.")
            return
        report = final_agent_report(list(run.events.all()))
        tasks, warning = parse_deferred_tasks(report["text"])
        if not warning and run.deferred_tasks.count() + len(tasks) > 20:
            warning = "A run may create at most 20 deferred tasks."
        if warning:
            AgentRun.objects.filter(pk=run_id).update(deferred_tasks_warning=warning)
            Task.objects.filter(pk=run.task_id, automatic_pause_reason="").update(
                automatic_pause_reason="Deferred-task report is invalid. Inspect the run before continuing the workflow.",
                updated_at=timezone.now(),
            )
        if tasks and not warning:
            try:
                with transaction.atomic():
                    create_run_deferred_tasks(run, tasks)
            except ValidationError as error:
                AgentRun.objects.filter(pk=run_id).update(deferred_tasks_warning="; ".join(error.messages))
                Task.objects.filter(pk=run.task_id, automatic_pause_reason="").update(
                    automatic_pause_reason="Deferred-task report could not be applied. Inspect the run before continuing the workflow.",
                    updated_at=timezone.now(),
                )
