import base64
import json
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import F, Q
from django.http import JsonResponse, QueryDict

from .architect_checks import investigation_answer
from .attachments import attachment_data, request_attachment
from .chat_history import turn_history
from .deferred import create_deferred_task as create_deferred, create_run_deferred_tasks, validate_deferred_task
from .external_work import ExternalWorkConflict, propose_external_work
from .forms import TaskForm, TaskLinkForm, ToolingProposalForm
from .models import AgentRun, ArchitectCheck, LinkType, ProjectChatTurn, RepositorySettings, Task, TaskLink, TaskVisualAttachment, ToolingProposal
from .search import search_tasks
from .similarity import settings_instance, suggestions
from .views import editing, planning, workflow
from .views.planning import current_architect_proposal

MAX_ID = 9223372036854775807
TEXT_PREVIEW = 20000
GATE_PREVIEW = 1000


class McpInputError(ValueError):
    pass


def fields(data, required, optional=()):
    if not required <= data.keys() or data.keys() - required - set(optional):
        raise McpInputError(f"Expected {', '.join(sorted(required))} and optional {', '.join(sorted(optional)) or 'no other fields'}.")


def integer(value, name, minimum=1, maximum=MAX_ID):
    if type(value) is not int or not minimum <= value <= maximum:
        raise McpInputError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def page(data):
    limit = integer(data.get("limit", 20), "limit", 1, 100)
    offset = integer(data.get("offset", 0), "offset", 0, MAX_ID - 101)
    return limit, offset


def text_page(data):
    return integer(data.get("limit", 10000), "limit", 1, 20000), integer(data.get("offset", 0), "offset", 0)


def text_slice(text, limit, offset):
    return {"content": text[offset:offset + limit], "offset": offset, "has_more": len(text) > offset + limit}


def paged(rows, limit, offset):
    """Return one page of rows (a queryset or list) and its offset/has_more metadata."""
    rows = list(rows[offset:offset + limit + 1])
    return rows[:limit], {"offset": offset, "has_more": len(rows) > limit}


def get_task(task_id):
    return Task.objects.filter(pk=integer(task_id, "task_id")).first()


def task_data(task):
    result = {
        "id": task.pk, "title": task.title,
        "kind": task.kind, "parent_id": task.parent_id,
        "status": task.status, "stage": task.stage, "state": task.approval_state,
        "version": task.version, "stage_version": task.stage_version, "work_cycle": task.work_cycle,
        "severity": task.severity, "manual_paused": task.manual_paused,
        "priority": task.priority, "finished": task.finished,
        "indexing_status": task.relates_indexing, "indexing_revision": task.indexing_revision,
        "updated_at": task.updated_at.isoformat(),
    }
    for key, text in (("request", task.request), ("plan", task.plan),
                      ("blocked_reason", task.blocked_reason), ("pause_reason", task.automatic_pause_reason)):
        result[key] = text[:TEXT_PREVIEW]
        result[f"{key}_truncated"] = len(text) > TEXT_PREVIEW
    attachment = request_attachment(task)
    result["request_attachment"] = attachment_data(attachment) if attachment else None
    return result


def link_data(link):
    return {
        "id": link.pk, "type_id": link.link_type_id, "type": link.link_type.name,
        "source_id": link.source_id, "target_id": link.target_id,
        "outward_description": link.link_type.outward_description,
        "inward_description": link.link_type.inward_description,
        "is_dependency": link.link_type.is_dependency,
    }


def run_data(run):
    return {
        "id": run.pk, "stage": run.stage, "status": run.status, "work_cycle": run.work_cycle, "brave_mode": run.brave_mode,
        "task_version": run.task_version, "created_at": run.created_at.isoformat(),
    }


def gate_data(decision):
    return {
        "id": decision.pk, "stage": decision.stage, "result": decision.result,
        "evidence": decision.evidence[:GATE_PREVIEW], "evidence_truncated": len(decision.evidence) > GATE_PREVIEW,
        "waiver": decision.waiver[:GATE_PREVIEW], "waiver_truncated": len(decision.waiver) > GATE_PREVIEW,
        "advanced": decision.advanced, "automatic": decision.automatic,
        "recorded_by": "automation" if decision.automatic else decision.recorded_by,
        "source_run_id": decision.source_run_id, "task_version": decision.task_version, "work_cycle": decision.work_cycle,
    }


def missing():
    return JsonResponse({"error": "Task not found."}, status=404)


def prior_chat_turns(request):
    run = getattr(request, "_managed_run", None)
    if run is None or run.stage != AgentRun.PROJECT or run.project_mode != AgentRun.ProjectMode.CHAT:
        return None
    current = ProjectChatTurn.objects.filter(run=run, session__deleted_at__isnull=True).first()
    if current is None:
        return None
    return current.session.turns.filter(sequence__lt=current.sequence).select_related("run")


def read_chat_history(request, data):
    fields(data, set(), ("limit", "offset"))
    limit, offset = page(data)
    turns = prior_chat_turns(request)
    if turns is None:
        return JsonResponse({"error": "Chat history is available only within its managed chat session."}, status=403)
    rows, page_info = paged(turns.order_by("-sequence"), limit, offset)
    return JsonResponse({
        "results": [{
            "run_id": turn.run_id, "sequence": turn.sequence, "status": turn.run.status,
            "user_preview": turn.user_message[:160], "user_truncated": len(turn.user_message) > 160,
        } for turn in rows],
        **page_info,
    })


def read_chat_history_turn(request, data):
    fields(data, {"run_id", "field"}, ("limit", "offset"))
    run_id = integer(data["run_id"], "run_id")
    if data["field"] not in ("user", "assistant", "answered_questions", "unverified_interrupted_output"):
        raise McpInputError("Invalid chat history field.")
    limit, offset = text_page(data)
    turns = prior_chat_turns(request)
    if turns is None:
        return JsonResponse({"error": "Chat history is available only within its managed chat session."}, status=403)
    turn = turns.filter(run_id=run_id).first()
    if turn is None:
        return JsonResponse({"error": "Chat history turn not found."}, status=404)
    history = turn_history(turn, include_intermediate=True)
    if data["field"] not in history:
        return JsonResponse({"error": "This field was not recorded for this turn."}, status=404)
    text = history[data["field"]]
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    return JsonResponse({"run_id": run_id, "field": data["field"], **text_slice(text, limit, offset)})


def search_task(request, data):
    fields(data, {"query"}, ("limit", "offset"))
    query = data["query"]
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > 200:
        raise McpInputError("query must be 1-200 characters.")
    limit, offset = page(data)
    tasks, page_info = paged(search_tasks(query.strip()).order_by("-updated_at", "-pk"), limit, offset)
    return JsonResponse({
        "results": [{
            "id": task.pk, "title": task.title,
            "request": task.request[:1000], "request_truncated": len(task.request) > 1000,
            "plan": task.plan[:1000], "plan_truncated": len(task.plan) > 1000,
            "status": task.status, "stage": task.stage, "severity": task.severity, "priority": task.priority,
        } for task in tasks],
        **page_info,
    })


def create_deferred_task(request, data):
    fields(data, {"title", "request"}, ("source_task_id",))
    try:
        title, description = validate_deferred_task(data["title"], data["request"])
    except ValueError as error:
        raise McpInputError(str(error)) from error
    source_id = data.get("source_task_id")
    if source_id is not None:
        source_id = integer(source_id, "source_task_id")
    managed_run = getattr(request, "_managed_run", None)
    if managed_run is not None:
        if source_id is not None and source_id != managed_run.task_id:
            return JsonResponse({"error": "Deferred drafts must belong to this run's task."}, status=403)
        source_id = managed_run.task_id
        try:
            task = create_run_deferred_tasks(managed_run, [(title, description, "related")])[0]
        except (ValueError, ValidationError) as error:
            raise McpInputError(str(error)) from error
    else:
        source = Task.objects.filter(pk=source_id).first() if source_id is not None else None
        if source_id is not None and source is None:
            return JsonResponse({"error": "Source task not found."}, status=404)
        task = create_deferred(title, description, source_task=source)
    return JsonResponse({
        "id": task.pk, "title": task.title, "status": task.status, "stage": task.stage,
        "source_task_id": source_id,
    }, status=201)


def list_tasks(request, data):
    fields(data, set(), ("limit", "offset", "status", "stage", "kind", "parent_id"))
    limit, offset = page(data)
    tasks = Task.objects.all()
    for key, choices in (("status", Task.Status.values), ("stage", Task.Stage.values), ("kind", Task.Kind.values)):
        if key in data:
            if not isinstance(data[key], str) or data[key] not in choices:
                raise McpInputError(f"Invalid {key}.")
            tasks = tasks.filter(**{key: data[key]})
    if "parent_id" in data:
        tasks = tasks.filter(parent_id=integer(data["parent_id"], "parent_id"))
    rows, page_info = paged(tasks.order_by("-updated_at", "-pk"), limit, offset)
    results = []
    for task in rows:
        item = task_data(task)
        for key in ("request", "plan", "blocked_reason", "pause_reason"):
            item.pop(key)
            item.pop(f"{key}_truncated")
        results.append(item)
    return JsonResponse({"results": results, **page_info})


def get_running_tasks(request, data):
    fields(data, set(), ("limit", "offset"))
    limit, offset = page(data)
    runs, page_info = paged(
        AgentRun.objects.filter(status__in=AgentRun.EXECUTING).select_related("task").order_by("-id"),
        limit, offset,
    )
    current_run = getattr(request, "_managed_run", None)
    results = []
    for run in runs:
        task = run.task
        item = {
            **run_data(run), "task_id": run.task_id,
            "task_title": task.title if task else None,
            "parent_id": task.parent_id if task else None,
            "cancel_requested": run.cancel_requested,
            "is_current_run": run.pk == current_run.pk if current_run else None,
        }
        if task is None:
            item.update({
                "project_mode": run.project_mode,
                "request": run.request_snapshot[:1000],
                "request_truncated": len(run.request_snapshot) > 1000,
            })
        results.append(item)
    return JsonResponse({"results": results, **page_info})


def read_task(request, data):
    fields(data, {"task_id"})
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    result = task_data(task)
    if task.kind == Task.Kind.EPIC:
        children = list(task.children.order_by("pk").values("id", "title", "status", "stage")[:21])
        result["children"] = children[:20]
        result["children_has_more"] = len(children) > 20
    runs = list(task.runs.order_by("-id")[:21])
    decisions = list(task.gate_decisions.order_by("-id")[:21])
    result["runs"] = [run_data(run) for run in runs[:20]]
    result["runs_has_more"] = len(runs) > 20
    result["gate_decisions"] = [gate_data(decision) for decision in decisions[:20]]
    result["gate_decisions_has_more"] = len(decisions) > 20
    records = list(task.external_work_records.all()[:21])
    result["external_work_records"] = [{
        "id": item.pk, "outcome": item.outcome, "submitted_by": item.submitted_by,
        "created_at": item.created_at.isoformat(),
    } for item in records[:20]]
    result["external_work_records_has_more"] = len(records) > 20
    links = list(TaskLink.objects.filter(Q(source=task) | Q(target=task)).select_related("link_type").order_by("pk")[:21])
    result["links"] = [link_data(link) for link in links[:20]]
    result["links_has_more"] = len(links) > 20
    proposal = current_architect_proposal(task)
    if proposal:
        plan = proposal["plan"]
        result["architect_proposal"] = {
            "run_id": proposal["run"].pk, "report_hash": proposal["hash"],
            "plan": plan[:TEXT_PREVIEW], "plan_truncated": len(plan) > TEXT_PREVIEW,
            "checks": [{"id": item["id"], "title": item["title"], "resolved": item["resolved"]}
                       for item in proposal["checks"]],
        }
    return JsonResponse(result)


def read_task_text(request, data):
    fields(data, {"task_id", "field"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    field = data["field"]
    if field not in ("request", "plan", "blocked_reason", "pause_reason", "architect_proposal"):
        raise McpInputError("Invalid task text field.")
    limit, offset = text_page(data)
    proposal = current_architect_proposal(task) if field == "architect_proposal" else None
    if field == "architect_proposal" and proposal is None:
        return JsonResponse({"error": "No current Architect proposal."}, status=404)
    text = proposal["plan"] if proposal else getattr(task, "automatic_pause_reason" if field == "pause_reason" else field)
    result = {"field": field, **text_slice(text, limit, offset), "version": task.version, "stage_version": task.stage_version}
    if proposal:
        result["report_hash"] = proposal["hash"]
    return JsonResponse(result)


def get_task_attachment_image(request, data):
    fields(data, {"task_id", "attachment_id"})
    task_id = integer(data["task_id"], "task_id")
    attachment_id = integer(data["attachment_id"], "attachment_id")
    attachment = TaskVisualAttachment.objects.filter(task_id=task_id, pk=attachment_id).first()
    if attachment is None:
        return JsonResponse({"error": "Attachment not found for this task."}, status=404)
    with attachment.image.open("rb") as image_file:
        return JsonResponse({
            "content_type": "image/png",
            "image_data": base64.b64encode(image_file.read()).decode("ascii"),
        })


def list_task_runs(request, data):
    fields(data, {"task_id"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    limit, offset = page(data)
    runs, page_info = paged(task.runs.order_by("-id"), limit, offset)
    return JsonResponse({"results": [run_data(run) for run in runs], **page_info})


def list_gate_decisions(request, data):
    fields(data, {"task_id"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    limit, offset = page(data)
    decisions, page_info = paged(task.gate_decisions.order_by("-id"), limit, offset)
    return JsonResponse({"results": [gate_data(item) for item in decisions], **page_info})


def list_task_decisions(request, data):
    fields(data, {"task_id"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    limit, offset = page(data)
    decisions, page_info = paged(task.approvals.order_by("-created_at", "-id"), limit, offset)
    return JsonResponse({
        "results": [{
            "id": item.pk, "kind": item.kind, "content": item.content[:GATE_PREVIEW],
            "content_truncated": len(item.content) > GATE_PREVIEW, "created_at": item.created_at.isoformat(),
        } for item in decisions],
        **page_info,
    })


def read_task_decision_text(request, data):
    fields(data, {"task_id", "decision_id"}, ("limit", "offset"))
    task_id = integer(data["task_id"], "task_id")
    decision_id = integer(data["decision_id"], "decision_id")
    limit, offset = text_page(data)
    task = Task.objects.filter(pk=task_id).first()
    decision = task.approvals.filter(pk=decision_id).first() if task else None
    if decision is None:
        return JsonResponse({"error": "Task decision not found."}, status=404)
    return JsonResponse({
        "id": decision.pk, **text_slice(decision.content, limit, offset),
    })


def architect_check_data(item):
    return {
        "id": item.pk, "run_id": item.run_id, "position": item.position, "title": item.title,
        "resolved": item.resolved, "question": item.question[:GATE_PREVIEW],
        "question_truncated": len(item.question) > GATE_PREVIEW,
        "context": item.context[:GATE_PREVIEW], "context_truncated": len(item.context) > GATE_PREVIEW,
    }


def list_architect_checks(request, data):
    fields(data, {"task_id"}, ("run_id", "limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    checks = ArchitectCheck.objects.filter(run__task=task)
    if "run_id" in data:
        run_id = integer(data["run_id"], "run_id")
        if not task.runs.filter(pk=run_id, stage=Task.Stage.ARCHITECT).exists():
            return JsonResponse({"error": "Architect run not found."}, status=404)
        checks = checks.filter(run_id=run_id)
    limit, offset = page(data)
    checks, page_info = paged(checks.order_by("-run_id", "position", "id"), limit, offset)
    return JsonResponse({
        "results": [architect_check_data(item) for item in checks],
        **page_info,
    })


def architect_check(data):
    task_id = integer(data["task_id"], "task_id")
    check_id = integer(data["check_id"], "check_id")
    return ArchitectCheck.objects.filter(pk=check_id, run__task_id=task_id).first()


def read_architect_check(request, data):
    fields(data, {"task_id", "check_id"})
    check = architect_check(data)
    if check is None:
        return JsonResponse({"error": "Architect check not found."}, status=404)
    return JsonResponse(architect_check_data(check))


def list_architect_check_decisions(request, data):
    fields(data, {"task_id", "check_id"}, ("limit", "offset"))
    check = architect_check(data)
    if check is None:
        return JsonResponse({"error": "Architect check not found."}, status=404)
    limit, offset = page(data)
    decisions, page_info = paged(check.decisions.order_by("id"), limit, offset)
    return JsonResponse({
        "results": [{
            "id": item.pk, "action": item.action, "resolved": item.resolved, "recorded_by": "human",
            "note": item.note[:GATE_PREVIEW], "note_truncated": len(item.note) > GATE_PREVIEW,
            "created_at": item.created_at.isoformat(),
        } for item in decisions],
        **page_info,
    })


def list_architect_check_investigations(request, data):
    fields(data, {"task_id", "check_id"}, ("limit", "offset"))
    check = architect_check(data)
    if check is None:
        return JsonResponse({"error": "Architect check not found."}, status=404)
    limit, offset = page(data)
    investigations, page_info = paged(check.investigations.select_related("run").order_by("id"), limit, offset)
    return JsonResponse({
        "results": [{
            "id": item.pk, "run_id": item.run_id, "status": item.run.status,
            "direction": item.direction[:GATE_PREVIEW], "direction_truncated": len(item.direction) > GATE_PREVIEW,
            "created_at": item.created_at.isoformat(),
        } for item in investigations],
        **page_info,
    })


def read_architect_check_text(request, data):
    fields(data, {"task_id", "check_id", "field"}, ("decision_id", "run_id", "limit", "offset"))
    check = architect_check(data)
    if check is None:
        return JsonResponse({"error": "Architect check not found."}, status=404)
    field = data["field"]
    if field in ("question", "context") and not ({"decision_id", "run_id"} & data.keys()):
        text = getattr(check, field)
    elif field == "decision_note" and "decision_id" in data and "run_id" not in data:
        decision = check.decisions.filter(pk=integer(data["decision_id"], "decision_id")).first()
        if decision is None:
            return JsonResponse({"error": "Check decision not found."}, status=404)
        text = decision.note
    elif field in ("investigation_direction", "investigation_answer") and "run_id" in data and "decision_id" not in data:
        investigation = check.investigations.select_related("run").filter(run_id=integer(data["run_id"], "run_id")).first()
        if investigation is None:
            return JsonResponse({"error": "Investigation not found."}, status=404)
        text = investigation.direction if field == "investigation_direction" else investigation_answer(investigation.run)
    else:
        raise McpInputError("Invalid field or associated decision_id/run_id.")
    limit, offset = text_page(data)
    return JsonResponse({
        "id": check.pk, "field": field, **text_slice(text, limit, offset),
    })


def read_gate_text(request, data):
    fields(data, {"task_id", "decision_id", "field"}, ("limit", "offset"))
    task_id = integer(data["task_id"], "task_id")
    decision_id = integer(data["decision_id"], "decision_id")
    limit, offset = text_page(data)
    if data["field"] not in ("evidence", "waiver"):
        raise McpInputError("field must be 'evidence' or 'waiver'.")
    task = Task.objects.filter(pk=task_id).first()
    decision = task.gate_decisions.filter(pk=decision_id).first() if task else None
    if decision is None:
        return JsonResponse({"error": "Gate decision not found."}, status=404)
    text = getattr(decision, data["field"])
    return JsonResponse({"id": decision.pk, "field": data["field"], **text_slice(text, limit, offset)})


def task_run(task_id, run_id):
    return AgentRun.objects.filter(
        Q(task_id=task_id) | Q(architect_investigation__proposal_check__run__task_id=task_id),
        pk=run_id,
    ).first()


def read_run(request, data):
    fields(data, {"task_id", "run_id"}, ("limit", "offset"))
    task_id = integer(data["task_id"], "task_id")
    run_id = integer(data["run_id"], "run_id")
    limit, offset = page(data)
    run = task_run(task_id, run_id)
    if run is None:
        return JsonResponse({"error": "Run not found."}, status=404)
    events, page_info = paged(run.events.order_by("id"), limit, offset)
    return JsonResponse({
        "id": run.pk, "task_id": run.task_id, "stage": run.stage, "status": run.status, "brave_mode": run.brave_mode,
        "work_cycle": run.work_cycle, "task_version": run.task_version,
        "error": run.error[:5000], "error_truncated": len(run.error) > 5000,
        "created_at": run.created_at.isoformat(),
        "events": [{"id": event.pk, "kind": event.kind, "content": event.content[:2000],
                    "content_truncated": len(event.content) > 2000, "created_at": event.created_at.isoformat()}
                   for event in events],
        **page_info,
    })


def read_run_error(request, data):
    fields(data, {"task_id", "run_id"}, ("offset", "limit"))
    task_id = integer(data["task_id"], "task_id")
    run_id = integer(data["run_id"], "run_id")
    limit, offset = text_page(data)
    run = task_run(task_id, run_id)
    if run is None:
        return JsonResponse({"error": "Run not found."}, status=404)
    return JsonResponse({"id": run.pk, **text_slice(run.error, limit, offset)})


def read_run_event(request, data):
    fields(data, {"task_id", "run_id", "event_id"}, ("offset", "limit"))
    task_id = integer(data["task_id"], "task_id")
    run_id = integer(data["run_id"], "run_id")
    event_id = integer(data["event_id"], "event_id")
    limit, offset = text_page(data)
    event = task_run(task_id, run_id)
    event = event.events.filter(pk=event_id).first() if event else None
    if event is None:
        return JsonResponse({"error": "Run event not found."}, status=404)
    return JsonResponse({
        "id": event.pk, "kind": event.kind, **text_slice(event.content, limit, offset),
    })


def list_links(request, data):
    fields(data, {"task_id"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    limit, offset = page(data)
    links, page_info = paged(TaskLink.objects.filter(Q(source=task) | Q(target=task)).select_related("link_type").order_by("pk"), limit, offset)
    return JsonResponse({"results": [link_data(link) for link in links], **page_info})


def similar_tasks(request, data):
    fields(data, {"task_id"}, ("limit", "offset"))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    limit, offset = page(data)
    rows, page_info = paged(suggestions(task, settings_instance()), limit, offset)
    results = []
    for row in rows:
        item = task_data(row["task"])
        for key in ("request", "plan", "blocked_reason", "pause_reason"):
            item.pop(key)
            item.pop(f"{key}_truncated")
        results.append({**item, "score": row["score"]})
    return JsonResponse({
        "indexing_status": task.relates_indexing, "indexing_revision": task.indexing_revision,
        "results": results, **page_info,
    })


def create_task(request, data):
    fields(data, {"title", "request"}, (
        "plan", "kind", "parent_id", "parent_version", "parent_stage_version",
    ))
    for name in ("title", "request", "plan"):
        if name in data and (not isinstance(data[name], str) or len(data[name]) > 20000):
            raise McpInputError(f"{name} must be a string of at most 20000 characters.")
    values = {"title": data["title"], "request": data["request"], "plan": data.get("plan", "")}
    if "kind" in data:
        if data["kind"] not in Task.Kind.values:
            raise McpInputError("kind must be epic or task.")
        values["kind"] = data["kind"]
    form = TaskForm(values)
    if not form.is_valid():
        return JsonResponse({"error": "Invalid task.", "fields": form.errors.get_json_data()}, status=400)
    if getattr(request, "_project_planning", False) and not form.cleaned_data["plan"].strip():
        return JsonResponse({"error": "Project planning requires a plan before creating work."}, status=400)
    parent_fields = {"parent_id", "parent_version", "parent_stage_version"} & data.keys()
    if parent_fields and parent_fields != {"parent_id", "parent_version", "parent_stage_version"}:
        raise McpInputError("A parent requires parent_id, parent_version, and parent_stage_version.")
    with transaction.atomic():
        parent = None
        if parent_fields:
            parent_id = integer(data["parent_id"], "parent_id")
            version = integer(data["parent_version"], "parent_version", 0)
            stage_version = integer(data["parent_stage_version"], "parent_stage_version", 0)
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=parent_id).update(stage_version=F("stage_version"))
            parent = Task.objects.select_for_update().filter(pk=parent_id).first()
            if (
                    parent is None or parent.kind != Task.Kind.EPIC or parent.is_stale(version, stage_version)
                    or parent.finished or parent.status in (Task.Status.DONE, Task.Status.ABANDONED)
                    or parent.stage not in (Task.Stage.DRAFT, Task.Stage.IMPLEMENTATION)
                    or parent.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
            ):
                return JsonResponse({"error": "The parent Epic is unavailable, active, or changed. Inspect it again."}, status=409)
            if form.cleaned_data["kind"] != Task.Kind.TASK:
                raise McpInputError("Only Tasks can be children of an Epic.")
        task = form.save(commit=False)
        task.parent = parent
        if parent and parent.stage == Task.Stage.IMPLEMENTATION:
            from .breakdown import EPIC_CHILD_REVISION_PAUSE

            task.automatic_pause_reason = EPIC_CHILD_REVISION_PAUSE
        task.save()
        if parent:
            parent.stage_version += 1
            parent.save(update_fields=["stage_version", "updated_at"])
    result = task_data(task)
    if parent:
        result["parent_stage_version"] = parent.stage_version
    return JsonResponse(result, status=201)


def call_view(request, task_id, view, values, *, actor=False):
    post = QueryDict("", mutable=True)
    for key, value in values.items():
        post[key] = str(value) if value is not None else ""
    request.POST = post
    request._mcp_action = True
    method = request.method
    request.method = "POST"
    try:
        response = view(request, task_id, **({"actor": "mcp"} if actor else {}))
    finally:
        request.method = method
    if response.status_code != 302:
        return response
    task = get_task(task_id)
    return JsonResponse(task_data(task))


def update_task(request, data):
    fields(data, {"task_id", "version", "stage_version"}, ("title", "request", "plan"))
    if not any(key in data for key in ("title", "request", "plan")):
        raise McpInputError("Provide at least one task field to update.")
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    for key in ("title", "request", "plan"):
        if key in data and (not isinstance(data[key], str) or len(data[key]) > 20000):
            raise McpInputError(f"{key} must be a string of at most 20000 characters.")
    values = {key: data.get(key, getattr(task, key)) for key in ("title", "request", "plan")}
    values.update(
        version=integer(data["version"], "version", 0), stage_version=integer(data["stage_version"], "stage_version", 0),
    )
    return call_view(request, task.pk, editing.task_edit, values)


def update_metadata(request, data):
    fields(data, {"task_id", "version", "stage_version"}, ("status", "severity", "blocked_reason"))
    if not any(key in data for key in ("status", "severity", "blocked_reason")):
        raise McpInputError("Provide at least one metadata field to update.")
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    for key in ("status", "severity", "blocked_reason"):
        if key in data and (not isinstance(data[key], str) or len(data[key]) > 20000):
            raise McpInputError(f"{key} must be a string of at most 20000 characters.")
    values = {key: data.get(key, getattr(task, key)) for key in ("status", "severity", "blocked_reason")}
    values.update(
        version=integer(data["version"], "version", 0),
        stage_version=integer(data["stage_version"], "stage_version", 0),
    )
    return call_view(request, task.pk, editing.set_task_metadata, values)


def relationship_types(request, data):
    fields(data, set(), ("limit", "offset"))
    limit, offset = page(data)
    items, page_info = paged(LinkType.objects.all(), limit, offset)
    return JsonResponse({"results": [{
        "id": item.pk, "name": item.name, "outward_description": item.outward_description,
        "is_dependency": item.is_dependency,
        "inward_description": item.inward_description,
    } for item in items], **page_info})


def link_task(request, data):
    fields(data, {"task_id", "target_id", "link_type_id", "direction"})
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    target_id = integer(data["target_id"], "target_id")
    link_type_id = integer(data["link_type_id"], "link_type_id")
    direction = data["direction"]
    if direction not in ("in", "out"):
        raise McpInputError("direction must be 'in' or 'out'.")
    form = TaskLinkForm({"target": target_id, "relation": f"{link_type_id}:{direction}"}, task=task)
    if not form.is_valid():
        return JsonResponse({"error": "Invalid relationship.", "fields": form.errors.get_json_data()}, status=400)
    link_type = LinkType.objects.get(pk=link_type_id)
    other = form.cleaned_data["target"]
    source, target = (task, other) if direction == "out" else (other, task)
    if link_type.outward_description == link_type.inward_description and source.pk > target.pk:
        source, target = target, source
    try:
        with transaction.atomic():
            managed_run = getattr(request, "_managed_run", None)
            if managed_run and link_type.is_dependency and target.pk == managed_run.task_id:
                link = TaskLink.objects.filter(link_type=link_type, source=source, target=target).first()
                created = link is None
                if created:
                    link = TaskLink(link_type=link_type, source=source, target=target)
                    link.save(blocking_run_id=managed_run.pk)
            else:
                link, created = TaskLink.objects.get_or_create(link_type=link_type, source=source, target=target)
    except ValidationError as error:
        return JsonResponse({"error": "; ".join(error.messages)}, status=409)
    if not created:
        return JsonResponse({"error": "This relationship already exists."}, status=409)
    return JsonResponse({"id": link.pk, "source_id": source.pk, "target_id": target.pk, "type_id": link_type.pk}, status=201)


def unlink_task(request, data):
    fields(data, {"task_id", "link_id"})
    task_id = integer(data["task_id"], "task_id")
    link_id = integer(data["link_id"], "link_id")
    with transaction.atomic():
        link = TaskLink.objects.select_for_update().filter(
            Q(source_id=task_id) | Q(target_id=task_id), pk=link_id,
        ).first()
        if link is None:
            return JsonResponse({"error": "Task relationship not found."}, status=404)
        link.delete()
    return JsonResponse({"removed": True, "id": link_id})


def approval(request, data, view):
    fields(data, {"task_id", "version", "stage_version"})
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    values = {
        "version": integer(data["version"], "version", 0),
        "stage_version": integer(data["stage_version"], "stage_version", 0),
    }
    return call_view(request, task.pk, view, values, actor=True)


def approve_request(request, data):
    return approval(request, data, workflow.approve_request)


def approve_plan(request, data):
    return approval(request, data, workflow.approve_plan)


def accept_plan(request, data):
    fields(data, {"task_id", "version", "stage_version", "run_id", "report_hash"})
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    if not isinstance(data["report_hash"], str):
        raise McpInputError("report_hash must be a string.")
    values = {
        "version": integer(data["version"], "version", 0),
        "stage_version": integer(data["stage_version"], "stage_version", 0),
        "run_id": integer(data["run_id"], "run_id"),
        "report_hash": data["report_hash"],
    }
    return call_view(request, task.pk, planning.use_architect_plan, values, actor=True)


def record_gate(request, data):
    fields(data, {"task_id", "version", "stage_version", "result", "evidence", "action"}, ("waiver",))
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    for key in ("result", "evidence", "action", "waiver"):
        if key in data and (not isinstance(data[key], str) or len(data[key]) > 20000):
            raise McpInputError(f"{key} must be a string of at most 20000 characters.")
    values = {
        "version": integer(data["version"], "version", 0),
        "stage_version": integer(data["stage_version"], "stage_version", 0),
        "result": data["result"], "evidence": data["evidence"], "action": data["action"],
        "waiver": data.get("waiver", ""),
    }
    return call_view(request, task.pk, workflow.record_gate, values, actor=True)


def propose_external_history(request, data):
    fields(data, {"task_id", "version", "stage_version", "events", "testing"}, {"review"})
    task = get_task(data["task_id"])
    if task is None:
        return missing()
    version = integer(data["version"], "version", 0)
    stage_version = integer(data["stage_version"], "stage_version", 0)
    try:
        payload = {"events": data["events"], "testing": data["testing"]}
        if "review" in data:
            payload["review"] = data["review"]
        record = propose_external_work(task.pk, version, stage_version, payload, submitted_by="mcp")
    except ExternalWorkConflict as error:
        return JsonResponse({"error": str(error)}, status=409)
    except ValueError as error:
        raise McpInputError(str(error)) from error
    return JsonResponse({
        "id": record.pk, "task_id": task.pk, "outcome": record.outcome,
        "review_url": f"/tasks/{task.pk}/external-work/{record.pk}/",
    }, status=201)


def propose_tooling(request, data):
    fields(data, {"purpose", "command", "usage"}, {"pitfalls"})
    if any(not isinstance(value, str) for value in data.values()):
        raise McpInputError("Tooling proposal fields must be strings.")
    form = ToolingProposalForm(data)
    if not form.is_valid():
        return JsonResponse({"error": "Invalid tooling proposal.", "fields": form.errors}, status=400)
    with transaction.atomic():
        RepositorySettings.objects.get_or_create(pk=1)
        if connection.vendor == "sqlite":
            RepositorySettings.objects.filter(pk=1).update(tooling=F("tooling"))
        RepositorySettings.objects.select_for_update().get(pk=1)
        proposal = ToolingProposal.objects.filter(
            outcome=ToolingProposal.Outcome.PENDING, **form.cleaned_data,
        ).first()
        created = proposal is None
        if created:
            proposal = form.save(commit=False)
            proposal.source_run = getattr(request, "_managed_run", None)
            proposal.save()
    return JsonResponse({
        "id": proposal.pk, "outcome": proposal.outcome, "created": created,
        "review_url": "/settings/#tooling-proposals",
        "message": "Pending human review; the trusted tooling guide and existing runs are unchanged.",
    }, status=201 if created else 200)


from . import conversations

OPERATIONS = {
    "read_chat_history": read_chat_history,
    "read_chat_history_turn": read_chat_history_turn,
    "list_comments": conversations.list_comments,
    "post_comment": conversations.post_comment,
    "read_comments": conversations.read,
    "list_participants": conversations.list_participants,
    "join_conversation": conversations.join,
    "get_task_attachment_image": get_task_attachment_image,
    "search_task": search_task,
    "create_deferred_task": create_deferred_task,
    "list_tasks": list_tasks,
    "get_running_tasks": get_running_tasks,
    "get_task": read_task,
    "get_task_text": read_task_text,
    "list_task_runs": list_task_runs,
    "list_task_decisions": list_task_decisions,
    "get_task_decision_text": read_task_decision_text,
    "list_architect_checks": list_architect_checks,
    "get_architect_check": read_architect_check,
    "list_architect_check_decisions": list_architect_check_decisions,
    "list_architect_check_investigations": list_architect_check_investigations,
    "get_architect_check_text": read_architect_check_text,
    "list_gate_decisions": list_gate_decisions,
    "get_gate_text": read_gate_text,
    "get_run": read_run,
    "get_run_error": read_run_error,
    "get_run_event": read_run_event,
    "similar_tasks": similar_tasks,
    "create_task": create_task,
    "update_task": update_task,
    "update_metadata": update_metadata,
    "relationship_types": relationship_types,
    "list_links": list_links,
    "link_task": link_task,
    "unlink_task": unlink_task,
    "approve_request": approve_request,
    "approve_plan": approve_plan,
    "accept_plan": accept_plan,
    "record_gate": record_gate,
    "propose_external_work": propose_external_history,
    "propose_tooling": propose_tooling,
}
