"""Task-scoped conversation operations for an attached RabbitMQ run."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from django.http import HttpRequest

from . import conversations
from .mcp_tasks import McpInputError
from .models import AgentRun


def conversation_request(run_id, message):
    run = AgentRun.objects.select_related("task").get(pk=run_id)
    if run.task_id is None or run.status not in AgentRun.EXECUTING or run.cancel_requested:
        return 403, {"error": "This run has no active task conversation."}
    task = run.task
    if (
        task.version != run.task_version or task.stage != run.stage
        or task.work_cycle != run.work_cycle or task.finished
    ):
        return 409, {"error": "The run no longer matches the task."}
    endpoint = message.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return 400, {"error": "Invalid conversation endpoint."}
    parts = urlsplit(endpoint)
    match = re.fullmatch(r"/api/tasks/([1-9][0-9]*)/(participants/|comments/|comments/read/)", parts.path)
    if parts.scheme or parts.netloc or parts.fragment or not match or int(match[1]) != run.task_id:
        return 403, {"error": "Only this run's task conversation is available."}
    operations = {
        ("POST", "participants/"): conversations.join,
        ("GET", "participants/"): conversations.list_participants,
        ("POST", "comments/read/"): conversations.read,
        ("POST", "comments/"): conversations.post_comment,
        ("GET", "comments/"): conversations.list_comments,
    }
    method = message.get("method")
    operation = operations.get((method, match[2]))
    if operation is None:
        return 405, {"error": "Method not available through the worker."}
    if method == "GET":
        if message.get("payload") is not None:
            return 400, {"error": "GET does not accept a body."}
        query = parse_qs(parts.query, keep_blank_values=True)
        if set(query) - {"limit", "offset"} or any(len(values) != 1 for values in query.values()):
            return 400, {"error": "Invalid conversation query."}
        try:
            data = {key: int(values[0]) for key, values in query.items()}
        except ValueError:
            return 400, {"error": "Pagination values must be integers."}
    else:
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
