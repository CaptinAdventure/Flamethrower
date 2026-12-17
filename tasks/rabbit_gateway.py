"""Project-wide reads and conversations, plus restricted task mutations."""

import json
import re
from django.core.exceptions import TooManyFieldsSent
from django.db import connection, transaction
from django.db.models import F
from django.http import HttpRequest, QueryDict
from django.urls import Resolver404, resolve
from urllib.parse import urlsplit

from flamethrower.rabbit_transport import MAX_MESSAGE
from . import conversations, local_api
from .mcp_tasks import MAX_ID, McpInputError
from .models import AgentRun, LinkType, RunEvent, Task

READ_OPERATIONS = frozenset({
    "read_chat_history", "read_chat_history_turn",
    "search_task", "list_tasks", "get_running_tasks", "get_task", "get_task_text", "list_task_runs",
    "get_run", "get_run_error", "get_run_event", "list_task_decisions",
    "get_task_decision_text", "list_gate_decisions", "get_gate_text",
    "list_architect_checks", "get_architect_check", "list_architect_check_decisions",
    "list_architect_check_investigations", "get_architect_check_text", "similar_tasks",
    "list_links", "list_comments", "list_participants", "get_task_attachment_image", "relationship_types",
})
PROJECT_PLANNING_WRITES = frozenset({"create_task", "update_task", "link_task", "approve_request", "approve_plan"})
PROJECT_CHAT_WRITES = PROJECT_PLANNING_WRITES | {"update_metadata"}
MAX_API_RESPONSE_BYTES = MAX_MESSAGE - 65536


def project_created_task_ids(run_id):
    ids = set()
    for content in RunEvent.objects.filter(run_id=run_id, kind="project task change").values_list("content", flat=True):
        change = json.loads(content)
        if change["operation"] == "create_task":
            ids.add(change["result"]["id"])
    return ids


def pending_project_approvals(run_id):
    run = AgentRun.objects.get(pk=run_id)
    if run.stage != AgentRun.PROJECT or run.project_mode != AgentRun.ProjectMode.PLANNING:
        return []
    ids = project_created_task_ids(run_id)
    approved = set(Task.objects.filter(pk__in=ids, approval_state=Task.ApprovalState.PLAN_APPROVED).values_list("pk", flat=True))
    return sorted(ids - approved)


def conversation_request(run_id, message):
    run = AgentRun.objects.select_related("task__parent").get(pk=run_id)
    if run.status not in AgentRun.EXECUTING or run.cancel_requested:
        return 403, {"error": "This run is no longer active."}
    task = run.task
    if task and (
            task.version != run.task_version or task.stage != run.stage
            or task.work_cycle != run.work_cycle or task.finished
    ):
        return 409, {"error": "The run no longer matches the task."}
    endpoint = message.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return 400, {"error": "Invalid API endpoint."}
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return 400, {"error": "Invalid API endpoint."}
    if parts.scheme or parts.netloc or parts.fragment or not parts.path.startswith("/api/"):
        return 403, {"error": "Only permitted project API operations are available."}
    method = message.get("method")
    if method == "GET":
        if message.get("payload") is not None:
            return 400, {"error": "GET does not accept a body."}
        try:
            match = resolve(parts.path)
        except Resolver404:
            return 403, {"error": "Only permitted project API operations are available."}
        operations = match.kwargs.get("operations", {})
        if match.func is not local_api.resource or operations.get("GET") not in READ_OPERATIONS:
            return 403, {"error": "Only permitted project API operations are available."}
        request = HttpRequest()
        request.method = "GET"
        request._managed_run = run
        try:
            request.GET = QueryDict(parts.query)
        except TooManyFieldsSent:
            return 400, {"error": "Too many query parameters."}
        request._body = b""
        path_values = {key: value for key, value in match.kwargs.items() if key != "operations"}
        response = local_api.dispatch_resource(request, {"GET": operations["GET"]}, **path_values)
        if len(response.content) > MAX_API_RESPONSE_BYTES:
            return 413, {"error": "Response is too large for the worker gateway; request a smaller page."}
        return response.status_code, json.loads(response.content)

    if method == "POST" and parts.path == "/api/tooling/proposals/":
        data = message.get("payload")
        if parts.query or not isinstance(data, dict) or len(json.dumps(data).encode("utf-8")) > 65536:
            return 400, {"error": "Expected a JSON object without query parameters."}
        with transaction.atomic():
            if connection.vendor == "sqlite":
                AgentRun.objects.filter(pk=run_id).update(cancel_requested=F("cancel_requested"))
            run = AgentRun.objects.select_for_update().get(pk=run_id)
            if run.status not in AgentRun.EXECUTING or run.cancel_requested:
                return 403, {"error": "This run is no longer active."}
            if run.task_id != (task.pk if task else None):
                return 409, {"error": "The run no longer matches the task."}
            if task:
                task = Task.objects.select_for_update().get(pk=run.task_id)
                if (
                        task.version != run.task_version or task.stage != run.stage
                        or task.work_cycle != run.work_cycle or task.finished
                ):
                    return 409, {"error": "The run no longer matches the task."}
            request = HttpRequest()
            request.method = "POST"
            request.content_type = "application/json"
            request._body = json.dumps(data).encode("utf-8")
            request._managed_run = run
            response = local_api.dispatch_resource(request, {"POST": "propose_tooling"})
            body = json.loads(response.content)
            if response.status_code == 201:
                RunEvent.objects.create(run=run, kind="tooling proposal", content=json.dumps(body, ensure_ascii=False))
        return response.status_code, body

    if task is not None and method == "POST" and parts.path in ("/api/tasks/deferred/", "/api/tasks/"):
        data = message.get("payload")
        if parts.query or not isinstance(data, dict) or len(json.dumps(data).encode("utf-8")) > 65536:
            return 400, {"error": "Expected a JSON object without query parameters."}
        operation = "create_deferred_task" if parts.path == "/api/tasks/deferred/" else "create_task"
        if operation == "create_task" and (
                data.get("kind") != Task.Kind.EPIC
                or {"parent_id", "parent_version", "parent_stage_version"} & data.keys()
        ):
            return 403, {"error": "Managed runs can create root Epics; use create_deferred_task for Tasks."}
        with transaction.atomic():
            if connection.vendor == "sqlite":
                AgentRun.objects.filter(pk=run_id).update(cancel_requested=F("cancel_requested"))
            run = AgentRun.objects.select_for_update().get(pk=run_id)
            if run.status not in AgentRun.EXECUTING or run.cancel_requested:
                return 403, {"error": "This run is no longer active."}
            if run.task_id != task.pk:
                return 409, {"error": "The run no longer matches the task."}
            task = Task.objects.select_for_update().get(pk=run.task_id)
            if (
                    task.version != run.task_version or task.stage != run.stage
                    or task.work_cycle != run.work_cycle or task.finished
            ):
                return 409, {"error": "The run no longer matches the task."}
            run.task = task
            request = HttpRequest()
            request.method = "POST"
            request.content_type = "application/json"
            request._body = json.dumps(data).encode("utf-8")
            request._managed_run = run
            response = local_api.dispatch_resource(request, {"POST": operation})
            if response.status_code < 400:
                content = response.content.decode("utf-8")
                if operation == "create_task":
                    content = json.dumps({"operation": operation, "result": json.loads(content)}, ensure_ascii=False)
                RunEvent.objects.create(run=run, kind="task protocol", content=content)
        return response.status_code, json.loads(response.content)

    if task is not None:
        try:
            match = resolve(parts.path)
        except Resolver404:
            match = None
        operation = match.kwargs.get("operations", {}).get(method) if match and match.func is local_api.resource else None
        if operation in ("link_task", "update_metadata"):
            data = message.get("payload")
            if parts.query or not isinstance(data, dict) or len(json.dumps(data).encode("utf-8")) > 65536:
                return 400, {"error": "Expected a JSON object without query parameters."}
            if match.kwargs.get("task_id") != task.pk:
                return 403, {"error": "A managed run may block only its own task."}
            if operation == "link_task" and (
                    data.get("direction") != "in"
                    or type(data.get("link_type_id")) is not int
                    or not 1 <= data["link_type_id"] <= MAX_ID
                    or not LinkType.objects.filter(pk=data.get("link_type_id"), is_dependency=True).exists()
            ):
                return 403, {"error": "A managed run may only add a prerequisite to its own task."}
            if operation == "update_metadata" and (
                    data.get("status") != Task.Status.BLOCKED or "severity" in data
            ):
                return 403, {"error": "A managed run may only block its own task."}
            with transaction.atomic():
                if connection.vendor == "sqlite":
                    AgentRun.objects.filter(pk=run_id).update(cancel_requested=F("cancel_requested"))
                run = AgentRun.objects.select_for_update().get(pk=run_id)
                if run.status not in AgentRun.EXECUTING or run.cancel_requested or run.task_id != task.pk:
                    return 403, {"error": "This run is no longer active."}
                task = Task.objects.select_for_update().get(pk=run.task_id)
                if (
                        task.version != run.task_version or task.stage != run.stage
                        or task.work_cycle != run.work_cycle or task.finished
                ):
                    return 409, {"error": "The run no longer matches the task."}
                request = HttpRequest()
                request.method = method
                request.content_type = "application/json"
                request._body = json.dumps(data).encode("utf-8")
                request._managed_run = run
                response = local_api.dispatch_resource(
                    request, {method: operation}, task_id=task.pk,
                )
                body = json.loads(response.content)
                if response.status_code < 400:
                    RunEvent.objects.create(
                        run=run, kind="task protocol",
                        content=json.dumps({"operation": operation, "result": body}, ensure_ascii=False),
                    )
            return response.status_code, body

    if (
            run.task_id is None and run.stage == AgentRun.PROJECT
            and run.project_mode in (AgentRun.ProjectMode.PLANNING, AgentRun.ProjectMode.CHAT)
    ):
        try:
            match = resolve(parts.path)
        except Resolver404:
            match = None
        operation = match.kwargs.get("operations", {}).get(method) if match and match.func is local_api.resource else None
        project_mode = run.project_mode
        allowed_writes = (
            PROJECT_PLANNING_WRITES if project_mode == AgentRun.ProjectMode.PLANNING else PROJECT_CHAT_WRITES
        )
        if operation in allowed_writes:
            data = message.get("payload")
            if parts.query or not isinstance(data, dict) or len(json.dumps(data).encode("utf-8")) > 65536:
                return 400, {"error": "Expected a JSON object without query parameters."}
            with transaction.atomic():
                if connection.vendor == "sqlite":
                    AgentRun.objects.filter(pk=run_id).update(cancel_requested=F("cancel_requested"))
                run = AgentRun.objects.select_for_update().get(pk=run_id)
                if (
                        run.status not in AgentRun.EXECUTING or run.cancel_requested or run.task_id is not None
                        or run.stage != AgentRun.PROJECT or run.project_mode != project_mode
                ):
                    message = (
                        "This project planning run is no longer active."
                        if project_mode == AgentRun.ProjectMode.PLANNING
                        else "This project chat run is no longer active."
                    )
                    return 403, {"error": message}
                path_values = {key: value for key, value in match.kwargs.items() if key != "operations"}
                if project_mode == AgentRun.ProjectMode.PLANNING:
                    if operation in ("approve_request", "approve_plan") and path_values["task_id"] not in project_created_task_ids(run_id):
                        return 403, {"error": "Project planning can approve only work created by this run."}
                    if operation == "approve_request":
                        plan = Task.objects.filter(pk=path_values["task_id"]).values_list("plan", flat=True).first()
                        if plan is not None and not plan.strip():
                            return 409, {"error": "Write a plan before approving this request."}
                    if operation == "update_task" and AgentRun.objects.filter(
                            task_id=path_values["task_id"], status=AgentRun.Status.INTERRUPTED,
                    ).exists():
                        return 409, {"error": "Acknowledge the task's interrupted run before editing it."}
                elif operation in ("update_task", "update_metadata", "approve_request", "approve_plan"):
                    target_id = path_values["task_id"]
                    if connection.vendor == "sqlite":
                        Task.objects.filter(pk=target_id).update(version=F("version"))
                    target = Task.objects.select_for_update().filter(pk=target_id).first()
                    if target and target.runs.filter(status__in=AgentRun.ACTIVE).exists():
                        return 409, {"error": "Finish or cancel the task's active run before editing it."}
                    if target and target.runs.filter(status=AgentRun.Status.INTERRUPTED).exists():
                        return 409, {"error": "Acknowledge the task's interrupted run before editing it."}
                request = HttpRequest()
                request.method = method
                request.META["CONTENT_TYPE"] = "application/json"
                request.content_type = "application/json"
                request._body = json.dumps(data).encode("utf-8")
                if project_mode == AgentRun.ProjectMode.PLANNING or (
                        project_mode == AgentRun.ProjectMode.CHAT and operation in ("approve_request", "approve_plan")
                ):
                    request._project_planning = True
                response = local_api.dispatch_resource(request, {method: operation}, **path_values)
                body = json.loads(response.content)
                if project_mode == AgentRun.ProjectMode.PLANNING:
                    should_audit = operation != "update_task" or body.get("version") != data.get("version")
                else:
                    should_audit = (
                            operation not in ("update_task", "update_metadata")
                            or body.get("version") != data.get("version")
                            or body.get("stage_version") != data.get("stage_version")
                    )
                if response.status_code < 400 and should_audit:
                    change = {
                        "operation": operation, "input": {**path_values, **data}, "result": body,
                    }
                    if operation == "link_task":
                        change["relationship"] = LinkType.objects.get(pk=body["type_id"]).outward_description
                    RunEvent.objects.create(run=run, kind="project task change", content=json.dumps(change, ensure_ascii=False))
            return response.status_code, body

    match = re.fullmatch(r"/api/tasks/([1-9][0-9]*)/(participants/|comments/|comments/read/)", parts.path)
    if not match:
        return 403, {"error": (
            "Managed agents can read project tasks and use project task conversations; "
            "other writes are restricted."
        )}
    operations = {
        ("POST", "participants/"): conversations.join,
        ("POST", "comments/read/"): conversations.read,
        ("POST", "comments/"): conversations.post_comment,
    }
    operation = operations.get((method, match[2]))
    if operation is None:
        return 405, {"error": "Method not available through the worker."}
    data = message.get("payload")
    if parts.query or not isinstance(data, dict) or len(json.dumps(data).encode("utf-8")) > 65536:
        return 400, {"error": "Expected a conversation JSON object without query parameters."}
    data = dict(data)
    if "task_id" in data:
        return 400, {"error": "Do not include task_id in the body."}
    data["task_id"] = int(match[1])
    try:
        request = HttpRequest()
        request._managed_run = run
        response = operation(request, data)
    except McpInputError as error:
        return 400, {"error": str(error)}
    return response.status_code, json.loads(response.content)
