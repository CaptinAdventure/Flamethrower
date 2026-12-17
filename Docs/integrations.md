# External agent integrations

## Project API skills

To install the bundled skills into an agent's workspace, run:

```text
python -m flamethrower.skill_installer /absolute/path/to/agent-workspace
```

Use the Python environment where Flamethrower is installed. This writes
`.agents/skills/flamethrower-*` in that workspace and refuses to overwrite an
existing skill. Copilot CLI discovers project skills there; reload the client
if needed. The installed helper requires Python 3.11+ and curl on PATH on
Linux, macOS, or Windows. The workspace may differ from the project whose
Flamethrower data the agent will use; give the helper that project's exact
path with `--project`. Both the project and its running Flamethrower instance
must be accessible on the agent's machine.

The helper takes an explicit project path, verifies that the responding
Flamethrower instance belongs to that project, and calls its local API using
curl without putting the API credential in command arguments. Start the
updated Flamethrower for that project before using the skills; an older
server must be restarted to provide project identity verification. Approval
and gate operations are recorded as MCP-agent decisions, not human decisions,
and can start runs. External-work submissions still require human confirmation.
The MCP server remains available.

## REST API

`GET /api/` lists resources and allowed methods on loopback. Resource requests
use a bearer token from the selected project's runtime record and are accepted
only from `127.0.0.1`. The bundled skill helper verifies the project and server
before sending the token. From a project with the skills installed:

```text
python .agents/skills/flamethrower-api/scripts/flamethrower_api.py --project . GET /api/
python .agents/skills/flamethrower-api/scripts/flamethrower_api.py --project . GET '/api/tasks/?limit=20'
```

Tasks, runs, checks, links and decisions use resource URLs. Lists use `limit`
and `offset` query parameters; text resources page by character offset.
Mutations use JSON with POST, PATCH or DELETE, and retain the same revision,
approval and permission checks as the UI. `/api/health/` uses an unauthenticated
loopback challenge to verify the server's identity.

The former `/api/mcp/` endpoints have been removed. Restart Flamethrower and
reload MCP clients after upgrading. Previously installed project skills and
their helper must also be updated from the bundled versions; the installer
does not overwrite existing files.

## Tooling proposals

Use MCP `propose_tooling(purpose, command, usage, pitfalls)` or authenticated
`POST /api/tooling/proposals/` to suggest reusable project tooling. Required
strings are `purpose` (1-200 characters), `command` (a script path or command,
1-1000), and `usage` (1-1000); optional `pitfalls` is at most 1000 characters.
Prefer project-relative paths and identify worker requirements and unverified
assumptions. Do not include secrets.

The response includes the pending proposal ID and review URL. An identical
pending submission returns the existing ID. Managed task and project runs can
submit suggestions, with source attribution supplied by the gateway rather
than the agent. Only a human can approve, edit or reject them in
**Project settings > Tooling**. Pending suggestions are not trusted prompt
guidance; approval appends the reviewed text for new runs only.

## Task conversations

Each task has a shared conversation for humans and agents, with replies,
mentions and agent read receipts. Agents can join and resume a task-specific
nickname through the API or MCP; nicknames are public identifiers, not
authentication. Presence means activity within the last two minutes, not a
confirmed connection. The conversation page refreshes its latest comments
automatically. Comments do not change the approved request or plan.

Managed task agents receive instructions for the curl-based helper. Workers
also attach a `flamethrower` MCP server to every ACP session, pointed at the
worker's project and its per-session gateway; it overrides any global MCP entry
with the same name (for Copilot, through `--additional-mcp-config`). Through
that gateway, managed agents can read project-wide task information and join,
read, and write conversations on any project task.
Developer agents are instructed to discover other running work and coordinate
shared files through task conversations; child agents also use the Epic conversation.
this is not a lock and cannot guarantee agents avoid conflicting edits. An explicitly selected
project planning run can create Ready work, approve its request and plan, edit
task content, and create links. It can approve only work created in that run;
it cannot change status or delete links through the gateway. Approvals may
start runs immediately. External agents can use MCP or the
API skills. Wait tools poll from the client for up to 50 seconds, so they do not
block the web server; agents must actively read or wait to receive comments.
See the `flamethrower-inspect` skill for the REST resources and cursor behavior.

## MCP server

After installing or updating dependencies and starting Flamethrower, configure
your MCP client to launch the standalone stdio server. For example:

```json
{
  "mcpServers": {
    "flamethrower": {
      "command": "/absolute/path/to/Flamethrower/.venv/bin/flamethrower-mcp"
    }
  }
}
```

Open `/agent/mcp` on a running Flamethrower instance for a configuration
with its executable filled in. In Copilot CLI, save it in the desired MCP
configuration scope and use `/mcp reload`; check `/mcp get flamethrower`
if an existing configuration pins a different project.

The MCP process uses its working directory as the project; start your agent
in the project opened in Flamethrower. Specify a project path only in
project-specific MCP configuration, never in the global configuration.
The server reads that project's runtime file, checks the PID, verifies the
server's identity, and uses the authenticated loopback HTTP API. Restart Flamethrower after upgrading
to apply the database migrations and load the expanded API, and restart the
MCP client connection to discover its tools. Stop or finish active runs before
restarting. Flamethrower's worker attaches its own MCP server to managed ACP
sessions, so this configuration is only needed for external agents.

Alternatively, run the script directly with the project's Python environment:
set `command` to `/absolute/path/to/Flamethrower/.venv/bin/python` and `args` to
`["/absolute/path/to/Flamethrower/flamethrower/mcp_stdio.py"]`.

`search_task` searches titles, requests and plans. `get_running_tasks` lists
executing project and task runs, including runs starting, waiting, or being
cancelled. It identifies the current managed run and returns task IDs and titles
for coordination; queued and interrupted runs are not included. Results are
snapshots of runs managed by this Flamethrower project, not file locks or a
guarantee that no external agent or other process is editing.
`list_tasks`, `get_task`,
`get_task_text`, `list_task_runs`, `get_run`, `get_run_error`, `get_run_event`,
`list_task_gate_decisions`, `get_gate_text`, and `find_similar_tasks` expose
task and run information. Paginated calls return `offset` and `has_more`, and truncated event or gate
previews can be read in chunks. Task text, run errors, and Architect proposals
also have paginated reads; revision and proposal hashes let clients detect
changes between pages. An MCP client may send these details to its agent provider.

`list_architect_checks` includes current and historical checks. Use
`list_architect_check_decisions`, `list_architect_check_investigations`, and
`get_architect_check_text` for human notes, sub-analyst status, direction, and
agent-reported answers. `get_run`, `get_run_error`, and `get_run_event` also
accept a sub-analyst run linked to the task. Analyst findings are not
independently verified. `list_task_decisions` and `get_task_decision_text`
expose approval and transition history; attribution is available only when
recorded in its content. Gate decisions separately record their actor.

The bundled direct-API skills expose the same reads.

`create_task` creates a Ready draft without approving it; project planning
requires a plan and subsequently approves the request and plan. To create a child Task, provide `parent_id` and the
Epic's current `parent_version` and `parent_stage_version`; refresh these
after each child is added. Only draft or Implementation-stage Epics can accept
children, and Implementation children require reconciliation. `update_task` and
`update_task_metadata` require the current `version` and `stage_version`
from `get_task` and use the same validation, run restrictions, and approval
invalidation as the UI. Relationships can be listed with
`list_relationship_types`; `list_task_links`,
`link_tasks`, and `unlink_tasks` manage relationships.

`approve_task_request`, `approve_task_plan`, `accept_architect_plan`, and
`record_task_gate` record MCP-agent decisions, not human decisions. They use
the same revision, run, evidence, and waiver checks as the UI. Approvals or
gate advancement can start agent runs, whose existing repository automatic
tool-approval policies still apply. MCP exposes no operation to approve or
resolve tool permissions, change permission allowlists, or start or cancel
runs directly. This API boundary is not a sandbox: trusted agents with other
local access may still interact with the app outside MCP.

`create_deferred_task` remains available for an unapproved Non-Accepted draft.
It takes a title and request, plus an optional
`source_task_id`; it creates an unapproved Non-Accepted draft and links it to
that task when supplied. Standalone MCP calls do not require an originating run.
Managed task runs may use this tool too: the source is automatically their
current task, and any supplied `source_task_id` must match it. Their drafts are
attributed to that run and share its 20-draft limit with structured reports.
Cancelled, completed, or stale runs cannot create drafts. Managed agents can
write to any task conversation; other task mutations remain restricted. Search before
creating or retrying, especially if a connection error leaves the result
unknown; submitting the same discovery through MCP and a structured report can
create duplicates.
