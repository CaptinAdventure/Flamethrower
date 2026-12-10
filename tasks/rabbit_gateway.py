"""Project-wide read access and task-scoped conversation access for a worker run."""

import json
import re
from urllib.parse import urlsplit

from django.core.exceptions import TooManyFieldsSent
from django.http import HttpRequest, QueryDict
from django.urls import Resolver404, resolve

from flamethrower.rabbit_transport import MAX_MESSAGE

from . import conversations, local_api
from .mcp_tasks import McpInputError
from .models import AgentRun


READ_OPERATIONS = frozenset({
    "search_task", "list_tasks", "get_task", "get_task_text", "list_task_runs",
    "get_run", "get_run_error", "get_run_event", "list_task_decisions",
    "get_task_decision_text", "list_gate_decisions", "get_gate_text",
    "list_architect_checks", "get_architect_check", "list_architect_check_decisions",
    "list_architect_check_investigations", "get_architect_check_text", "similar_tasks",
    "list_links", "list_comments", "list_participants", "relationship_types", "list_work_types",
})
MAX_API_RESPONSE_BYTES = MAX_MESSAGE - 65536


def conversation_request(run_id, message):
    run = AgentRun.objects.select_related("task").get(pk=run_id)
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

    match = re.fullmatch(r"/api/tasks/([1-9][0-9]*)/(participants/|comments/|comments/read/)", parts.path)
    if not match or int(match[1]) != run.task_id:
        return 403, {"error": (
            "Managed agents can read project tasks; writes are limited to this run's task conversation."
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
    data["task_id"] = run.task_id
    try:
        response = operation(HttpRequest(), data)
    except McpInputError as error:
        return 400, {"error": str(error)}
    return response.status_code, json.loads(response.content)
