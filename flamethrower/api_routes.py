from string import Formatter
from urllib.parse import urlencode

RESOURCES = (
    ("tooling_proposals", "tooling/proposals/", {"POST": "propose_tooling"}),
    ("chat_history", "chat/history/", {"GET": "read_chat_history"}),
    ("chat_history_turn", "chat/history/{run_id}/", {"GET": "read_chat_history_turn"}),
    ("task_search", "tasks/search/", {"GET": "search_task"}),
    ("deferred_tasks", "tasks/deferred/", {"POST": "create_deferred_task"}),
    ("running_tasks", "tasks/running/", {"GET": "get_running_tasks"}),
    ("tasks", "tasks/", {"GET": "list_tasks", "POST": "create_task"}),
    ("task", "tasks/{task_id}/", {"GET": "get_task", "PATCH": "update_task"}),
    ("task_comments", "tasks/{task_id}/comments/", {"GET": "list_comments", "POST": "post_comment"}),
    ("task_comments_read", "tasks/{task_id}/comments/read/", {"POST": "read_comments"}),
    ("task_participants", "tasks/{task_id}/participants/", {"GET": "list_participants", "POST": "join_conversation"}),
    ("task_attachment_image", "tasks/{task_id}/attachments/{attachment_id}/", {"GET": "get_task_attachment_image"}),
    ("task_metadata", "tasks/{task_id}/metadata/", {"PATCH": "update_metadata"}),
    ("task_text", "tasks/{task_id}/text/", {"GET": "get_task_text"}),
    ("task_runs", "tasks/{task_id}/runs/", {"GET": "list_task_runs"}),
    ("task_run", "tasks/{task_id}/runs/{run_id}/", {"GET": "get_run"}),
    ("task_run_error", "tasks/{task_id}/runs/{run_id}/error/", {"GET": "get_run_error"}),
    ("task_run_event", "tasks/{task_id}/runs/{run_id}/events/{event_id}/", {"GET": "get_run_event"}),
    ("task_decisions", "tasks/{task_id}/decisions/", {"GET": "list_task_decisions"}),
    ("task_decision", "tasks/{task_id}/decisions/{decision_id}/", {"GET": "get_task_decision_text"}),
    ("gate_decisions", "tasks/{task_id}/gate-decisions/", {"GET": "list_gate_decisions", "POST": "record_gate"}),
    ("gate_decision", "tasks/{task_id}/gate-decisions/{decision_id}/", {"GET": "get_gate_text"}),
    ("architect_checks", "tasks/{task_id}/architect-checks/", {"GET": "list_architect_checks"}),
    ("architect_check", "tasks/{task_id}/architect-checks/{check_id}/", {"GET": "get_architect_check"}),
    ("architect_check_decisions", "tasks/{task_id}/architect-checks/{check_id}/decisions/", {"GET": "list_architect_check_decisions"}),
    ("architect_check_investigations", "tasks/{task_id}/architect-checks/{check_id}/investigations/", {"GET": "list_architect_check_investigations"}),
    ("architect_check_text", "tasks/{task_id}/architect-checks/{check_id}/text/", {"GET": "get_architect_check_text"}),
    ("similar_tasks", "tasks/{task_id}/similar-tasks/", {"GET": "similar_tasks"}),
    ("task_links", "tasks/{task_id}/links/", {"GET": "list_links", "POST": "link_task"}),
    ("task_link", "tasks/{task_id}/links/{link_id}/", {"DELETE": "unlink_task"}),
    ("request_approval", "tasks/{task_id}/request-approval/", {"POST": "approve_request"}),
    ("plan_approval", "tasks/{task_id}/plan-approval/", {"POST": "approve_plan"}),
    ("architect_plan_acceptance", "tasks/{task_id}/architect-plan-acceptance/", {"POST": "accept_plan"}),
    ("external_work_proposals", "tasks/{task_id}/external-work-proposals/", {"POST": "propose_external_work"}),
    ("relationship_types", "relationship-types/", {"GET": "relationship_types"}),
)


def operation_request(operation, values):
    values = {key: value for key, value in values.items() if value is not None}
    for _, route, methods in RESOURCES:
        for method, name in methods.items():
            if name != operation:
                continue
            keys = [field for _, field, _, _ in Formatter().parse(route) if field]
            params = {key: values.pop(key) for key in keys}
            endpoint = "/api/" + route.format(**params)
            if method == "GET" and values:
                endpoint += "?" + urlencode(values)
            return method, endpoint, values if method in ("POST", "PATCH") else None
    raise ValueError(f"Unknown API operation: {operation}")
