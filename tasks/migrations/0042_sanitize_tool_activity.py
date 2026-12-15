import json

from django.db import migrations


_ACTIVE_STATUSES = {"pending", "starting", "running", "waiting", "waiting_answer"}
_IDENTITY_FIELDS = ("toolCallId", "kind", "title", "status")
_ORIGIN_FIELDS = ("kind", "title", "rawInput", "nonReadKind")
_DECISION_FIELDS = (
    "selectedOption", "automatic", "origin", "taskId", "reason", "allowedMcpRule",
    "allowedFetchDomain", "allowedDirectory", "allowedCommandPrefixes", "allowedCommandPrefix",
    "model", "probability",
)


def _sanitize_tool_call(tool_call):
    if not isinstance(tool_call, dict):
        return {"redacted": True, "outcome": "unknown"}
    sanitized = {
        key: tool_call[key] for key in _IDENTITY_FIELDS
        if isinstance(tool_call.get(key), str)
    }
    if "rawInput" in tool_call:
        sanitized["rawInput"] = tool_call["rawInput"]
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        sanitized["locations"] = [
            {"path": location["path"]}
            for location in locations
            if isinstance(location, dict) and isinstance(location.get("path"), str)
        ]
    status = tool_call.get("status")
    sanitized["outcome"] = status if isinstance(status, str) else "unknown"
    origin = tool_call.get("originToolCall")
    if isinstance(origin, dict):
        sanitized["originToolCall"] = {
            key: origin[key] for key in _ORIGIN_FIELDS
            if (key == "rawInput" and key in origin) or isinstance(origin.get(key), str)
        }
    return sanitized


def _encoded(data):
    return json.dumps(data, indent=2, ensure_ascii=False)


def _sanitize_tool_event(content):
    try:
        data = json.loads(content)
    except (TypeError, ValueError, RecursionError):
        return _encoded({"redacted": True, "outcome": "unknown"})
    if not isinstance(data, dict) or not any(
            key in data for key in (*_IDENTITY_FIELDS, "rawInput", "locations")
    ):
        return _encoded({"redacted": True, "outcome": "unknown"})
    return _encoded(_sanitize_tool_call(data))


def _sanitize_permission_decision(content):
    try:
        data = json.loads(content)
    except (TypeError, ValueError, RecursionError):
        return _encoded({"redacted": True, "decision": "unknown"})
    if not isinstance(data, dict):
        return _encoded({"redacted": True, "decision": "unknown"})
    sanitized = {key: data[key] for key in _DECISION_FIELDS if key in data and key != "selectedOption"}
    option = data.get("selectedOption")
    if isinstance(option, dict):
        sanitized["selectedOption"] = {
            key: option[key] for key in ("optionId", "name", "kind")
            if isinstance(option.get(key), str)
        }
    elif "selectedOption" in data:
        sanitized["redacted"] = True
    if isinstance(data.get("toolCall"), dict):
        sanitized["toolCall"] = _sanitize_tool_call(data["toolCall"])
    else:
        sanitized["redacted"] = True
    return _encoded(sanitized)


def sanitize_tool_activity(apps, schema_editor):
    AgentRun = apps.get_model("tasks", "AgentRun")
    if AgentRun.objects.filter(status__in=_ACTIVE_STATUSES).exists():
        raise RuntimeError(
            "Stop agent and worker writers and drain active runs before sanitizing historical tool activity."
        )

    PermissionRequest = apps.get_model("tasks", "PermissionRequest")
    for permission_id, tool_call in PermissionRequest.objects.values_list("pk", "tool_call").iterator():
        sanitized = _sanitize_tool_call(tool_call)
        if sanitized != tool_call:
            PermissionRequest.objects.filter(pk=permission_id).update(tool_call=sanitized)

    RunEvent = apps.get_model("tasks", "RunEvent")
    for event_id, kind, content in RunEvent.objects.filter(
            kind__in=("tool", "permission decision"),
    ).values_list("pk", "kind", "content").iterator():
        sanitized = (
            _sanitize_tool_event(content) if kind == "tool"
            else _sanitize_permission_decision(content)
        )
        if sanitized != content:
            RunEvent.objects.filter(pk=event_id).update(content=sanitized)


class Migration(migrations.Migration):
    # One-way logical cleanup. Backups and SQLite journals or free pages may still retain old values.
    dependencies = [
        ("tasks", "0041_task_brave_mode"),
    ]

    operations = [
        migrations.RunPython(sanitize_tool_activity),
    ]
