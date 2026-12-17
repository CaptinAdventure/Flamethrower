import argparse
import base64
import binascii
import hashlib
import hmac
import http.client
import json
import math
import os
import psutil
import re
import secrets
import time
import tempfile
from mcp.server.fastmcp import FastMCP, Image
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .api_routes import operation_request
    from .launcher import read_runtime_record
else:
    from api_routes import operation_request
    from launcher import read_runtime_record

server = FastMCP("Flamethrower")
project_path = Path.cwd()


def request_json(connection, endpoint, data, headers=None, *, method="POST"):
    connection.request(method, endpoint, body=json.dumps(data).encode("utf-8") if data is not None else None, headers={
        "Content-Type": "application/json", **(headers or {}),
    })
    response = connection.getresponse()
    image_read = method == "GET" and re.fullmatch(
        r"/api/tasks/[1-9][0-9]*/attachments/[1-9][0-9]*/", urlsplit(endpoint).path,
    )
    limit = 7_000_000 if image_read else 4_000_000
    body = response.read(limit + 1)
    if len(body) > limit:
        raise RuntimeError("The Flamethrower response was too large; search with a smaller limit.")
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError) as error:
        raise RuntimeError(f"Flamethrower returned invalid JSON (HTTP {response.status}); the request outcome may be unknown.") from error
    if response.status >= 400:
        message = result.get("error", "Request failed.") if isinstance(result, dict) else "Request failed."
        if isinstance(result, dict) and result.get("fields"):
            message += f" Details: {json.dumps(result['fields'], ensure_ascii=False)}"
        raise RuntimeError(f"Flamethrower HTTP {response.status}: {message}")
    return result


def call_api(endpoint, data, *, method="POST"):
    storage = project_path / ".flamethrower"
    connection_file = os.environ.get("FLAMETHROWER_API_CONNECTION")
    path = Path(connection_file) if connection_file else storage / "server.json"
    if connection_file and not path.is_absolute():
        raise RuntimeError("The worker connection file must be an absolute path.")
    if storage.is_symlink() or path.is_symlink():
        raise RuntimeError(f"Refusing symlinked project storage or runtime record: {path}")
    try:
        record = read_runtime_record(path)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Cannot read Flamethrower runtime record: {error}") from error
    if record is None:
        if connection_file:
            raise RuntimeError("The worker gateway connection file is missing.")
        raise RuntimeError(
            f"Flamethrower runtime record is missing for project {project_path}. "
            "Check the MCP server's project argument and start Flamethrower for that project."
        )
    if "token" not in record:
        raise RuntimeError("The runtime record has no API token. Restart Flamethrower.")
    try:
        running = psutil.pid_exists(record["pid"])
    except (OSError, OverflowError, psutil.Error) as error:
        raise RuntimeError("Cannot verify the Flamethrower PID.") from error
    if not running:
        raise RuntimeError("Flamethrower PID is not running; the runtime record is stale.")
    connection = http.client.HTTPConnection("127.0.0.1", record["port"], timeout=10)
    try:
        challenge = secrets.token_urlsafe(24)
        health = request_json(connection, "/api/health/", {"challenge": challenge})
        proof = hmac.new(
            record["token"].encode("ascii"), f"{record['pid']}:{challenge}".encode("ascii"), hashlib.sha256,
        ).hexdigest()
        if (
                not isinstance(health, dict) or health.get("pid") != record["pid"]
                or not isinstance(health.get("proof"), str)
                or not hmac.compare_digest(health["proof"].encode("utf-8"), proof.encode("ascii"))
        ):
            raise RuntimeError("The process at the recorded port is not the expected Flamethrower instance.")
        return request_json(connection, endpoint, data, {"Authorization": f"Bearer {record['token']}"}, method=method)
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError(
            "Cannot reach Flamethrower; the request outcome may be unknown. "
            "Before retrying task creation, search for the task."
        ) from error
    finally:
        connection.close()


@server.tool()
def propose_tooling(purpose: str, command: str, usage: str, pitfalls: str = "") -> dict:
    """Propose reusable tooling for human approval; never edits the trusted guide or executes commands.

    purpose: 1-200 characters. command: script path or exact command, 1-1000 characters.
    usage: when/how to use it, 1-1000 characters. pitfalls: optional limitations, at most 1000 characters.
    Prefer project-relative paths; identify worker requirements and distinguish tested use from assumptions.
    Do not include secrets. Duplicate pending submissions reuse the existing proposal.
    """
    return task_operation("propose_tooling", purpose=purpose, command=command, usage=usage, pitfalls=pitfalls)


@server.tool()
def create_deferred_task(title: str, request: str, source_task_id: int | None = None) -> dict:
    """Create an unapproved deferred draft. Managed task runs automatically link it to their current task;
    source_task_id must be omitted or match that task. Otherwise, optionally link it to an existing source task."""
    return task_operation("create_deferred_task", title=title, request=request, source_task_id=source_task_id)


@server.tool()
def search_task(query: str, limit: int = 20, offset: int = 0) -> dict:
    """Search task titles, requests and plans; use offset and has_more for pagination."""
    return task_operation("search_task", query=query, limit=limit, offset=offset)


def task_operation(operation, **values):
    method, endpoint, data = operation_request(operation, values)
    return call_api(endpoint, data, method=method)


def _attachment_bytes(task_id, attachment_id):
    result = task_operation("get_task_attachment_image", task_id=task_id, attachment_id=attachment_id)
    if not isinstance(result, dict) or result.get("content_type") != "image/png":
        raise RuntimeError("The attachment response is not a PNG image.")
    try:
        image = base64.b64decode(result["image_data"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error) as error:
        raise RuntimeError("The attachment response contains invalid image data.") from error
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 5 * 1024 * 1024:
        raise RuntimeError("The attachment response contains invalid PNG data.")
    return image


@server.tool()
def read_task_attachment_image(task_id: int, attachment_id: int) -> Image:
    """Read an authorized task attachment as image content. Use its metadata ID, not its browser URL."""
    return Image(data=_attachment_bytes(task_id, attachment_id), format="png")


@server.tool()
def stage_task_attachment_image(task_id: int, attachment_id: int) -> str:
    """Fallback if image tool content is unavailable: stage a PNG in the worker workspace for image viewing.
    The worker deletes staged images at session end. Never copy them into the repository."""
    directory = os.environ.get("FLAMETHROWER_IMAGE_DIRECTORY")
    if not directory:
        raise RuntimeError("Temporary image staging is available only in a managed worker session.")
    image = _attachment_bytes(task_id, attachment_id)
    path = Path(directory)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError("The temporary image directory is not a safe directory.")
    ignore = path / ".gitignore"
    try:
        with ignore.open("x", encoding="utf-8") as file:
            file.write("*\n")
    except FileExistsError:
        if ignore.is_symlink() or not ignore.is_file() or ignore.read_text(encoding="utf-8") != "*\n":
            raise RuntimeError("The temporary image directory is not safely ignored by Git.")
    with tempfile.NamedTemporaryFile(dir=directory, prefix="attachment-", suffix=".png", delete=False) as output:
        output.write(image)
        return output.name


@server.tool()
def join_task_conversation(task_id: int, nickname: str | None = None) -> dict:
    """Join a task conversation or resume its issued nickname and saved read position."""
    return task_operation("join_conversation", task_id=task_id, nickname=nickname)


@server.tool()
def list_task_participants(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List task conversation participants and their recent activity; presence is an estimate."""
    return task_operation("list_participants", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def post_task_comment(task_id: int, nickname: str, subject: str, body: str, reply_to: int | None = None) -> dict:
    """Post a task comment or reply. Nicknames are public identifiers, not authentication."""
    return task_operation("post_comment", task_id=task_id, nickname=nickname, subject=subject, body=body, reply_to=reply_to)


@server.tool()
def read_task_comments(task_id: int, nickname: str, only_for_me: bool = False) -> dict:
    """Read the next page, recording receipts and advancing this nickname's task cursor."""
    return task_operation("read_comments", task_id=task_id, nickname=nickname, only_for_me=only_for_me)


def _poll(read, done, timeout):
    """Call read every half second until done(result) or timeout; return (last result, done)."""
    if not math.isfinite(timeout) or not 0 <= timeout <= 50:
        raise ValueError("timeout must be between 0 and 50 seconds.")
    deadline = time.monotonic() + timeout
    while True:
        result = read()
        if done(result):
            return result, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result, False
        time.sleep(min(.5, remaining))


@server.tool()
def wait_for_task_comments(task_id: int, nickname: str, timeout: float = 30, only_for_me: bool = False) -> dict:
    """Poll for new comments from others for up to 50 seconds; timeout returns an empty result."""
    result, found = _poll(
        lambda: read_task_comments(task_id, nickname, only_for_me),
        lambda result: any(row["sender"] != nickname for row in result["results"]),
        timeout,
    )
    return result if found else {**result, "results": []}


@server.tool()
def wait_for_task_reply(task_id: int, nickname: str, comment_id: int, timeout: float = 30) -> dict:
    """Wait for the first direct reply without advancing the read cursor."""
    return _poll(
        lambda: task_operation("read_comments", task_id=task_id, nickname=nickname, reply_to=comment_id),
        lambda result: bool(result["results"]),
        timeout,
    )[0]


@server.tool()
def propose_external_work(
        task_id: int, version: int, stage_version: int, events: list[dict[str, str]],
        testing: dict[str, str], review: dict[str, str] | None = None,
) -> dict:
    """Propose external work for human review; this never changes task state.

    Events are ordered and each needs stage (planning, architect, developer, testing, review, finished,
    or other), actor, and description; when and evidence are optional strings. Testing requires result
    (passed, failed, or unverified), evidence, and waiver; waiver must be nonempty for failed or
    unverified results. Optional legacy review evidence is retained as history, not a gate.
    Never claim checks passed without actual evidence.
    """
    return task_operation(
        "propose_external_work", task_id=task_id, version=version, stage_version=stage_version,
        events=events, testing=testing, **({"review": review} if review is not None else {}),
    )


@server.tool()
def list_tasks(limit: int = 20, offset: int = 0, status: str | None = None, stage: str | None = None,
               kind: str | None = None, parent_id: int | None = None) -> dict:
    """List tasks, optionally filtered by status, stage, kind, or parent. Paginate with offset and has_more."""
    return task_operation("list_tasks", limit=limit, offset=offset, status=status, stage=stage,
                          kind=kind, parent_id=parent_id)


@server.tool()
def get_running_tasks(limit: int = 20, offset: int = 0) -> dict:
    """List executing agent runs across the project, including project runs; paginate with offset and has_more.

    Starting and waiting runs and cancellation requests are included. Results are a snapshot, not a file lock.
    """
    return task_operation("get_running_tasks", limit=limit, offset=offset)


@server.tool()
def get_task(task_id: int) -> dict:
    """Get a task, revisions, recent runs and gate decisions, links, and any current Architect proposal."""
    return task_operation("get_task", task_id=task_id)


@server.tool()
def get_task_text(task_id: int, field: str, limit: int = 10000, offset: int = 0) -> dict:
    """Read task text in character-offset pages: request, plan, blocked_reason, pause_reason, or architect_proposal."""
    return task_operation("get_task_text", task_id=task_id, field=field, limit=limit, offset=offset)


@server.tool()
def list_task_runs(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List a task's runs, paginated with offset and has_more."""
    return task_operation("list_task_runs", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def list_task_decisions(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List task approval and transition history. Attribution is in the recorded content, not a separate field."""
    return task_operation("list_task_decisions", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def get_task_decision_text(task_id: int, decision_id: int, limit: int = 10000, offset: int = 0) -> dict:
    """Read an approval or transition record in character-offset pages."""
    return task_operation("get_task_decision_text", task_id=task_id, decision_id=decision_id, limit=limit, offset=offset)


@server.tool()
def list_architect_checks(task_id: int, run_id: int | None = None, limit: int = 20, offset: int = 0) -> dict:
    """List current and historical Architect checks, optionally for one Architect run."""
    return task_operation("list_architect_checks", task_id=task_id, run_id=run_id, limit=limit, offset=offset)


@server.tool()
def get_architect_check(task_id: int, check_id: int) -> dict:
    """Read an Architect check, including question and context previews."""
    return task_operation("get_architect_check", task_id=task_id, check_id=check_id)


@server.tool()
def list_architect_check_decisions(task_id: int, check_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List human notes and resolve/reopen decisions for an Architect check."""
    return task_operation("list_architect_check_decisions", task_id=task_id, check_id=check_id, limit=limit, offset=offset)


@server.tool()
def list_architect_check_investigations(task_id: int, check_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List sub-analyst investigation runs and human directions for an Architect check."""
    return task_operation("list_architect_check_investigations", task_id=task_id, check_id=check_id, limit=limit, offset=offset)


@server.tool()
def get_architect_check_text(
        task_id: int, check_id: int, field: str, decision_id: int | None = None,
        run_id: int | None = None, limit: int = 10000, offset: int = 0,
) -> dict:
    """Read check text in character-offset pages.

    field is question, context, decision_note (requires decision_id), investigation_direction,
    or investigation_answer (both require the investigation's run_id). Analyst answers are
    agent-reported and not independently verified. An unfinished run has no completed answer.
    """
    return task_operation(
        "get_architect_check_text", task_id=task_id, check_id=check_id, field=field,
        decision_id=decision_id, run_id=run_id, limit=limit, offset=offset,
    )


@server.tool()
def list_task_gate_decisions(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List a task's gate decisions, including attribution and evidence previews."""
    return task_operation("list_gate_decisions", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def get_gate_text(task_id: int, decision_id: int, field: str, limit: int = 10000, offset: int = 0) -> dict:
    """Read gate evidence or waiver in character-offset pages; field is evidence or waiver."""
    return task_operation("get_gate_text", task_id=task_id, decision_id=decision_id, field=field, limit=limit, offset=offset)


@server.tool()
def get_run(task_id: int, run_id: int, limit: int = 20, offset: int = 0) -> dict:
    """Read a task or linked Architect sub-analyst run; events may contain sensitive project content."""
    return task_operation("get_run", task_id=task_id, run_id=run_id, limit=limit, offset=offset)


@server.tool()
def get_run_error(task_id: int, run_id: int, limit: int = 10000, offset: int = 0) -> dict:
    """Read a task run or linked Architect sub-analyst run's error in character-offset pages."""
    return task_operation("get_run_error", task_id=task_id, run_id=run_id, limit=limit, offset=offset)


@server.tool()
def get_run_event(task_id: int, run_id: int, event_id: int, limit: int = 10000, offset: int = 0) -> dict:
    """Read a task run or linked sub-analyst event in pages; it may contain sensitive project data."""
    return task_operation("get_run_event", task_id=task_id, run_id=run_id, event_id=event_id, limit=limit, offset=offset)


@server.tool()
def find_similar_tasks(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """Get indexed similarity suggestions for an existing task, including indexing status."""
    return task_operation("similar_tasks", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def create_task(
        title: str, request: str, plan: str = "", kind: str = "epic",
        parent_id: int | None = None, parent_version: int | None = None, parent_stage_version: int | None = None,
) -> dict:
    """Create an unapproved Epic or Task. For an Epic child, provide the parent's current revisions."""
    return task_operation(
        "create_task", title=title, request=request, plan=plan, kind=kind,
        parent_id=parent_id, parent_version=parent_version, parent_stage_version=parent_stage_version,
    )


@server.tool()
def update_task(
        task_id: int, version: int, stage_version: int,
        title: str | None = None, request: str | None = None, plan: str | None = None,
) -> dict:
    """Edit a task using current revisions. Changes may invalidate prior approvals; active runs block edits."""
    return task_operation(
        "update_task", task_id=task_id, version=version, stage_version=stage_version,
        title=title, request=request, plan=plan,
    )


@server.tool()
def update_task_metadata(
        task_id: int, version: int, stage_version: int, status: str | None = None,
        severity: str | None = None, blocked_reason: str | None = None,
) -> dict:
    """Update status, severity, or blocking reason using current revisions."""
    return task_operation(
        "update_metadata", task_id=task_id, version=version, stage_version=stage_version,
        status=status, severity=severity, blocked_reason=blocked_reason,
    )


@server.tool()
def list_relationship_types(limit: int = 20, offset: int = 0) -> dict:
    """List relationship IDs and their outward and inward descriptions, with pagination."""
    return task_operation("relationship_types", limit=limit, offset=offset)


@server.tool()
def list_task_links(task_id: int, limit: int = 20, offset: int = 0) -> dict:
    """List a task's relationships, paginated with offset and has_more."""
    return task_operation("list_links", task_id=task_id, limit=limit, offset=offset)


@server.tool()
def link_tasks(task_id: int, target_id: int, link_type_id: int, direction: str = "out") -> dict:
    """Link existing tasks using an advertised relationship ID and direction: out or in."""
    return task_operation("link_task", task_id=task_id, target_id=target_id, link_type_id=link_type_id, direction=direction)


@server.tool()
def unlink_tasks(task_id: int, link_id: int) -> dict:
    """Remove a relationship involving the given task."""
    return task_operation("unlink_task", task_id=task_id, link_id=link_id)


@server.tool()
def approve_task_request(task_id: int, version: int, stage_version: int) -> dict:
    """Approve a Ready task's request as an MCP agent. This can start an Architect run."""
    return task_operation("approve_request", task_id=task_id, version=version, stage_version=stage_version)


@server.tool()
def approve_task_plan(task_id: int, version: int, stage_version: int) -> dict:
    """Approve a saved plan as an MCP agent. This can start a Developer run."""
    return task_operation("approve_plan", task_id=task_id, version=version, stage_version=stage_version)


@server.tool()
def accept_architect_plan(task_id: int, version: int, stage_version: int, run_id: int, report_hash: str) -> dict:
    """Accept the exact current Architect proposal as an MCP agent. This can start a Developer run."""
    return task_operation(
        "accept_plan", task_id=task_id, version=version, stage_version=stage_version,
        run_id=run_id, report_hash=report_hash,
    )


@server.tool()
def record_task_gate(
        task_id: int, version: int, stage_version: int, result: str, evidence: str,
        action: str, waiver: str = "",
) -> dict:
    """Record a Testing or Review decision as an MCP agent. Advancing may start another run.

    result is passed, failed, or unverified; action is save or advance. Advancing failed or
    unverified results requires a waiver. Supply actual evidence, not an unverified claim.
    """
    return task_operation(
        "record_gate", task_id=task_id, version=version, stage_version=stage_version,
        result=result, evidence=evidence, action=action, waiver=waiver,
    )


def main():
    parser = argparse.ArgumentParser(description="Flamethrower MCP stdio server.")
    parser.add_argument("project", nargs="?", default=".", help="Project directory (default: current directory)")
    args = parser.parse_args()
    global project_path
    project_path = Path(args.project).expanduser().resolve()
    if not project_path.is_dir():
        parser.error(f"Project directory does not exist: {project_path}")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
