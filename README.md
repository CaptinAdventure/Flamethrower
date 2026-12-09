# Flamethrower

A personal command center where one developer directs AI coding agents across
all their machines, approving each plan, change and review before work moves
forward. Flamethrower is built for a single owner, not a team. Requests, plans,
approvals and run activity are stored in the project's `.flamethrower/` SQLite
database.

## Run

Install Python 3.11 or newer, then from this application directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/flamethrower /path/to/project
```

ACP connections use RabbitMQ workers exclusively, including on the launcher
machine. Configure the broker and start a worker as described under
**RabbitMQ workers**, then add it from the discovered workers under **ACPs**.
Manage endpoints there at runtime: add, edit, enable/disable, prioritize, or delete them.
Direct TCP ACP connections and the `--acp-port` launcher option are no longer
supported. On upgrade, direct endpoints are disabled and their original
addresses are preserved on historical runs. Configure a real worker ID,
enable the endpoint, then check its connection before using it again.
Endpoint CRUD is available to any web user who can reach the application
because it has no end-user login.
Tasks default to **Automatic — highest-priority available ACP**; the lowest numeric
priority is preferred, with endpoint ID as a deterministic tie-breaker. Edit a
task to select a specific enabled ACP instead. Each worker endpoint allows one
session. Active and unacknowledged interrupted runs count toward the limit.
Automatic endpoint selection
chooses again for every new run. Concurrent agents can modify the same project files.
ACP status is derived from run history and the last
successful/failed ACP initialization; use **Check connection** on the endpoint
list to refresh it. The endpoint list links busy endpoints to their run and task.
Approve the request, then generate or enter and approve a plan. The workflow
starts eligible agent runs automatically and displays their activity and
one-time permission requests. The agent can send project content to its
configured provider.

When an agent needs clarification, the task waits for a human answer. Supported
ACP form questions and explicitly marked questions appear on the task page; the
answer is sent to the same live session. An ambiguous response without a
recognized completion signal also waits for review instead of advancing. If an
Architect plan block is malformed, Flamethrower tells the agent why and asks it
to resend the block once; a second rejection waits for review with the reason.
An answer does not approve changes to the request, plan, or tool permissions.
If the application stops while waiting, the original question is cancelled and
the interrupted run requires review. ACP form elicitation is an unstable
protocol feature and depends on the agent supporting it.

Worker permission requests require manual approval unless a saved rule matches.
For eligible URL requests, choose **Allow once**,
**Always allow &lt;domain&gt;**, or **Deny**. Domain rules apply to the exact host
across tasks and workers in this repository, including any path and port, but
not subdomains or shell commands. Remove saved domains under **ACPs**.
URLs are agent-reported; rules do not enforce redirect destinations.

For eligible shell commands, **Always allow** can save an executable or a more
specific command prefix across tasks. Rules saved from worker runs apply to all
workers; rules saved from local runs remain local. Quoted arguments are
supported; shell expansions and unsupported operators still require manual
approval. Every component of a command joined by `&&` or `||` must match a saved
prefix. Executable paths and commands are agent-reported, not independently
verified; allowing an interpreter permits arbitrary code. Remove saved rules
under **ACPs**.

Saved repository paths and other MCP-server rules are not applied to worker
runs: the launcher cannot validate another machine's filesystem paths. The
`flamethrower` MCP server is allowed by default, including
on workers; its rule can be removed under **ACPs**. Server names are reported
by the agent, not independently verified, and mismatched reported tool kinds
still require separate approval. Copilot's own saved permissions remain
in effect and may allow tools without a prompt. Neither permission handling nor
the worker is a sandbox.

New change requests are **Epics**; standalone **Tasks** are also available.
Epics use **Draft → Architect → Breakdown → Implementation → Testing →
Review → Finished**; Tasks use **Draft → Architect → Developer → Testing →
Finished**.
Tasks already in Review retain that stage so existing runs and decisions are
not interrupted. Reopening an approved finished Task returns it to Testing with
a new work cycle.
The Epic workflow assumes a fresh database; existing records are retained as
standalone Tasks rather than converted into Epics.
Attention labels identify tasks awaiting human input without moving them out
of their stage. Approve the request before architecture. The Architect can
propose a plan through a separate ACP session. Beneath a proposal, **Accept**
approves the plan and starts a breakdown for an Epic (or Developer for a
standalone Task), **Refine** collects feedback for a
new Architect run, and **Abandon** marks the task Abandoned. Accept and Abandon
take effect immediately; Refine opens inline with Save/Cancel and records nothing
until Save. These actions update the task page in place. A plan may
also be entered and approved manually. After Epic plan approval, an agent
proposes Tasks and links. Review and edit the JSON breakdown or ask the agent
to refine it; approval creates the children and links atomically. The approved
Epic plan and child scope authorize each child to run Developer and Testing.
The Epic displays its child statuses and the index shows Done and
Abandoned counts. After all children are Done or Abandoned, separate Epic
Testing and Review assess the entire request and plan. Abandoned work is not
evidence that the request was implemented. If an Epic gate fails, reconcile
the breakdown to amend or add Tasks before rerunning the Epic gates.
Editing the request requires renewed request approval; editing an approved
plan requires renewed plan approval.
After a workflow pause, a completed developer turn remains in Developer until
you inspect and approve it, or refuse it with feedback to start another
Developer run.

Session activity has its own page with the shared task header, run history,
input snapshots, and live updates. Open it from a task's session link or run
history. Agent thinking updates supplied by ACP are retained in run activity;
they can contain sensitive data. Earlier discarded updates cannot be recovered,
and an ACP may not provide thinking. Approvals, permissions, and run controls
stay on the task page.

Tasks have incrementing numeric IDs, severity (Blocker, Critical, Major, Minor or
Trivial; default Major), a status, and a global display priority. The index lists
top-level Epics and Tasks with counts of direct children by status. Drag rows or
use their arrow buttons to reorder them; lower priority numbers come first.
Reordering is disabled during search, and child tasks can leave gaps in the
displayed numbers. Stage changes preserve priority. This ordering does not
change the scheduler's run-claim order.

Tasks also have a work type, defaulting to **Task**, including existing tasks.
The built-in types are Bug, Enabler, Story, Improvement, Task, Sub-task, Test,
Test Plan, Test Execution, and Event. Manage these and add custom types in
**Work types** in Django admin: each has a title, short description, and built-in
icon or optional uploaded PNG, JPEG, GIF, or WebP. Uploaded icons
take precedence and are stored under `.flamethrower/media/work_types/`.
Choose a type when creating a task or change it under **Task details** on its
Edit page. Types are descriptive; Sub-task does not create a parent link or
change workflow rules. Types in use cannot be deleted, and the default type
can be renamed but cannot be deleted.

After a task is indexed, its page suggests a work type by comparing the task
text with the configured type names and descriptions using the local similarity
model. The suggestion does not change the selected type; review it in Task
details. Changes to type descriptions trigger recalculation. Suggestions are
experimental and depend on the configured descriptions.

Human-created tasks start Ready; agent-created tasks start Non-Accepted and
must be explicitly set to Ready before advancing. Change status and severity
in the task's Edit page. Blocked requires a reason
describing the external constraint, and Blocked or Abandoned tasks cannot
advance or start runs. Finish or cancel an active run before blocking or
abandoning its task. Set the status back to Ready, then continue the workflow
if it is paused. Done is assigned on workflow
completion, and reopening returns the task to Ready. Status does not replace
Testing or Review gate results. Dependency links prevent dependent work from
starting or advancing until the prerequisite is Done or Abandoned. During upgrade, existing finished tasks become Done; agent-created
drafts become Non-Accepted and other existing tasks become Ready.

Use **Link task** in the task header or **Linked tasks** panel to open the
dedicated link-management page. Choose a relationship and search existing
tasks by ID or title. Selecting a search result submits the link; **Unlink**
on the management page removes it. Linked
tasks are grouped by relationship, with stage, severity, priority, and status.
**Create linked task** collects a title and requested change, then creates a
Ready task in Draft and links it when submitted. The new request still needs
approval before work starts. New link/unlink events appear in both tasks'
link history, preserving the relationship labels and titles at that time.
Changes use standard POST submissions and redirect back to the management
page; validation errors stay on that page with the submitted inputs.
Without JavaScript, the existing-task picker uses a standard dropdown and
form submission. Other links remain descriptive. Dependencies cannot form cycles.

A normal **Link task** click opens the management page in a popover. Middle
clicks, modifier clicks, and the browser's new-tab/window actions still open
the original URL normally. Close the popover with **Close**, **Back to task**,
or Escape; the task's linked-task summary refreshes afterward. Links opt into
this behavior with `data-popover`, optionally using
`data-popover-refresh="task-links"` to refresh that section on close.
Popover target pages must allow same-origin framing; this is enabled only
for link-management responses, not globally.

Quick task entry suggests a title locally using `google/flan-t5-small`. Press
Enter to create the task, or use the arrow to review the suggestion before
saving. The model is downloaded on first use; if generation fails, enter a
title manually. If it produces a repetitive or empty title, the request text is
used instead and a notice is shown. The suggestion uses up to 512 input tokens;
the full request is preserved.

Flamethrower also indexes task titles and requests in the background using
the local `BAAI/bge-small-en-v1.5` sentence model. Existing tasks are queued
on upgrade, and new tasks start pending. Its pinned model files are downloaded
from Hugging Face on first use and cached by the Hugging Face libraries; task
text is processed locally and is not sent to Hugging Face. The model is English
and long inputs are truncated, so suggestions can miss relevant tasks. Model
weights and inference dependencies require additional disk space and memory.
Embeddings are stored in the project's database and may contain information
about task text.

Open **Similarity settings** in Django admin to change the minimum cosine
similarity, maximum suggestions, and model token limit. Changing the token
limit reindexes all tasks; changing the threshold or result limit takes effect
immediately. Similar tasks are suggestions, not links: accept one to create a
Relates link or dismiss it for that task. A dismissed suggestion can reappear
after either task is edited or reindexed. Parent and child tasks already have a
hierarchy relationship, so they are not suggested or linked descriptively to
one another; existing dependency links are preserved. Edits to titles or requests requeue
indexing; plan-only edits do not. Failed jobs show an error and a Retry button
on the task page. Interrupted jobs are requeued on the next launch. The worker
runs only in the `flamethrower` launcher, not when using `manage.py runserver`.
On shutdown the launcher waits for the current model operation to finish.

Workflow progression is automatic for eligible work. After request approval, it
starts an Architect run if no plan exists, then waits for you to accept and
approve the plan. It never approves the request, plan, or Epic breakdown for you.
Approved children and standalone Tasks run Developer and Testing, advancing
on a structured passing gate recommendation, and sends a structured rework
recommendation back to Developer. It pauses for ACP permission requests,
agent errors or interruptions, unclear or held gate reports, request/plan
changes, when no enabled ACP endpoint is free, or the third return to the same
gate. An interruption reserves only its assigned endpoint until acknowledged.
Independent child Tasks can run concurrently and edit the same checkout; their
work is not isolated. An unresolved dependency cannot be added while the
dependent Task is running or has an unacknowledged interrupted run.
Agent recommendations are not independent verification; the ACP server remains
trusted and can modify files or execute commands.

When the workflow is paused and a Developer run completes, review it and choose
**Approve** or **Refuse** rather than continuing past the decision. Approving
advances to Testing; refusing requires feedback and starts a new Developer run.
**Continue workflow** is unavailable while an approval, permission,
interruption acknowledgement, or gate decision is required. Resolve the
required action first; a simple pause with no outstanding decision can be
continued explicitly. Existing approved tasks are not launched as a migration
side effect; use **Continue workflow** on an eligible idle task after upgrading.

Task Testing and Epic Testing and Review can use manual evidence, separate Copilot ACP sessions, or
both. When automation pauses at a gate, record a human result and evidence; a
failed or NOT_YET_VERIFIED Task result requires an explicit recorded waiver to
advance. Epic gates require a passing result and cannot be waived. Saving results without advancing is supported. A completed agent
turn does not prove the gate passed. Review sessions use the same configured server: independent
review and read-only enforcement are NOT_YET_VERIFIED. Testing and review
agents can modify files or execute commands; the server is trusted, not
sandboxed. The Review prompt receives the recorded testing result,
evidence and waiver, which may be sent to the agent's provider.
Testing and Review agents are asked for an explicit structured recommendation.
When a human gate decision is required, Next action shows action buttons rather
than an expanded form.
Choose **Pass** to record evidence and advance, **Fail** or **Hold** to record a
failed or NOT_YET_VERIFIED result without advancing, or **Waiver / Force** to
advance with an explicit waiver. **Return to Developer** asks for rework feedback;
**Run / Rerun** confirms starting another Copilot session. Each action opens an
inline form with **Save** and **Cancel**; selecting an action records nothing.
Saving Pass or Waiver / Force clears the previous stage's pause and continues
to the next stage automatically. Fail and Hold leave the workflow paused. A
confirmation states the saved result and transition.
Next action shows the request, plan, or current run report being assessed,
including recorded gate evidence when available. Agent reports may prefill
evidence, but are not independently verified. Rework suggestions require human
confirmation, and failed or unverified
results still require a human waiver to advance. Older or malformed reports are
shown without inferring a recommendation and can be assessed manually.
Testing can return a Task to Developer under the same approved plan;
the next developer prompt receives the rework reason and latest result from
that stage. Each return starts a new work cycle requiring another developer
run and a new Testing decision; waivers remain available. Prior
evidence remains in the history.

The Architect is instructed to inspect context and propose a design without
editing files or running project commands. These instructions are **not
enforced**: the trusted ACP server may run commands, modify files, or use saved
permissions without prompting. Read-only isolation is **NOT_YET_VERIFIED**.
Agent proposals are not verified and require explicit human acceptance and plan
approval. Interrupted runs require inspection and acknowledgement. New runs
retain their complete prepared initial prompt in run activity; older runs may
not have one recorded.

Runs are queued as Pending and dispatched by the `flamethrower` launcher when
an ACP has capacity. Automatically selected ACPs are chosen at dispatch;
explicit selections wait for that ACP. Disabled ACPs and ACPs with a recorded
connection error are skipped until enabled or successfully checked. Pending runs survive launcher restarts.
New ACP sessions are named `[<task id>:<phase>] <Task title>` when the agent
advertises title support; run activity records the stored title or failure.
On restart, dispatched runs are marked interrupted and pending questions are
cancelled. Sessions are not reattached or replayed. Inspect the worker and
checkout, then acknowledge the interruption before starting another run.
Interrupted turns remain unverified.
The queue is not processed by `manage.py runserver`.

Use **Ask about the project** on the task board for a standalone ACP inquiry.
Its prompt includes non-completed, non-abandoned tasks; the agent can query task
details and links without MCP and can ask human questions using the usual run
controls. Proposed links are recorded for individual human approval or rejection;
they are not created by the task-block protocol until approved. Project inquiries
share ACP capacity, permission handling, history, and interruption handling
with task runs, but do not advance a task workflow. The agent is instructed not
to modify files or directly change tasks; this is not enforced isolation, and
configured ACP/MCP permissions may allow modifications.

Architects receive unfinished task summaries, existing links and relationship
descriptions. They can query other task details with a `FLAMETHROWER_TASKQUERY`
block or create links with a `FLAMETHROWER_TASKLINK` block, without MCP. Link
descriptions are from the current task's perspective; for example, "is blocked
by" means the other task blocks this one. Links are saved immediately and
audited, even if the run is interrupted or its plan is rejected. Review them
alongside the Architect's proposal. Dependency links enforce execution order.

New Architect proposals separate their design, components, dependencies, risks,
permissions, verification, alternatives and diagrams. Material unverified claims
become proposal checks. A human can add notes, explicitly resolve or reopen each
check, or start a separate ACP investigation with optional direction. Analyst
findings are not independently verified and do not resolve a check automatically.
Accepting a plan with unresolved checks is allowed but shows a warning; the
approval records the checks and available findings as they stood at acceptance.
Refinement receives the recorded findings and notes. Older free-form proposals
remain available.

Work performed outside Flamethrower can be recorded from the task's **External
work** section. Enter an ordered, attributed timeline and actual Testing
evidence, then review and confirm the proposal. Failed or unverified Testing
requires an explicit waiver. Confirmation finishes the task without creating
agent runs or inventing request or plan approvals; the submitted history and
gate decisions remain visible. MCP can submit an external-work proposal, but
only confirmation in the UI applies it. A changed task or active/interrupted run
must be resolved before confirmation. Epic integration gates cannot be replaced
by an external-work record. External claims are not independently verified.

The ACP server determines its own tools and saved permissions. The app does not
sandbox the agent or technically enforce the plan; some operations may not
prompt. Trust the server and review changes before proceeding. Each ACP endpoint
has a configurable session limit. If a run is interrupted, inspect the server
and project before acknowledging it; work may have continued after disconnect.
An agent turn ending is not independent verification. Run activity and
permissions can contain sensitive data in the local database.

Task agents can create up to 20 unapproved Draft tasks per run using a
`FLAMETHROWER_DEFERRED_TASKS` block, including prerequisites and follow-ups.
When the block ends a turn, drafts and their links are saved immediately and
the agent receives the result before continuing; they persist if the run is
interrupted. Dependency links enforce execution order.
An unresolved prerequisite cannot be added to work already running; stop the
dependent work before creating that link. A rejected in-turn block creates no
drafts.
The older final-report format is also supported: malformed final reports pause
the workflow for inspection. Drafts require human review and are not
automatically executed. Agents may miss or omit work; creating a draft does not
complete the approved scope.

Omit the project argument to use the current directory. The command creates
`.flamethrower/` in that project, runs database migrations, binds a free
web port on all interfaces, and opens the browser. Protect the port with the
host firewall. Use `--no-browser` to print the URL
without opening it. While running, `.flamethrower/server.json` contains the
launcher PID, the Flamethrower web port, and a local API
credential. Treat this file as sensitive; the launcher creates it with
owner-only permissions. The launcher
removes its record on normal shutdown, Ctrl+C, and SIGTERM on a best-effort
basis. A forced termination or crash can leave a stale file; its presence does
not prove the process is running or the port is listening. A subsequent launch
under the project lock replaces a valid stale record. An invalid or symlinked
runtime file is left untouched and prevents startup. Stop with Ctrl+C.

## RabbitMQ workers

RabbitMQ endpoints let the launcher use Copilot on another Windows or macOS
machine without exposing an ACP listener or the HTTP API on that machine.
Workers are the only supported ACP connection type. Workers are trusted and
can execute commands and modify their own checkout; this is not isolation.

Install this updated package in a Python 3.11+ environment on the launcher.
On each worker, either install the package or keep a checkout of this updated
Flamethrower source and install only `aio-pika>=9.5,<10` in its Python environment.
The standalone script and API helper do not require Django or the local model
dependencies. Copilot CLI must be installed and signed in on each worker.
The default worker command starts a separate
`copilot --acp` stdio process for each connection. Activate the Python
environment before starting the worker so the agent can run
`python -m flamethrower.api_client`. The API helper also requires curl.

Configure `FLAMETHROWER_RABBITMQ_URL` in the launcher and worker environments.
Use an `amqps://` URL with broker credentials and a dedicated virtual host
for this project. RabbitMQ's default `guest` account is not intended for
remote connections. Use separate broker accounts and restrict permissions
to the project's queues and presence exchange; do not put credentials in the
repository or command arguments. Standard AMQP TLS URL options, including CA settings,
are handled by aio-pika. Do not disable certificate validation.

Start a worker from its activated environment:

```text
python -m flamethrower.rabbit_worker --worker-id windows-demo --project "<absolute local checkout>"
```

For a lightweight worker without installing the application package, run
`python "<Flamethrower source>/flamethrower/rabbit_worker.py"` with the same
arguments instead. The source checkout must contain the helper modules too.
The worker supplies their import path to its child process automatically.

On the Mac, use its Python command, a different worker ID such as `mac-demo`,
and that machine's absolute checkout path. To override how Copilot starts,
append `--command` followed by the executable and its arguments. The command
must speak ACP over stdin/stdout; use stderr for diagnostics. Keep the
worker terminal open throughout the demo. On Windows, use a native executable
such as `copilot.exe`; `.cmd` and `.bat` launchers are rejected rather than
silently invoking a shell.

### Junie and Claude workers

Run one worker and configure one endpoint for each provider. Authenticate each
provider on its worker machine before starting its worker. Provider credentials
stay in the worker's environment or provider account; do not put them in
RabbitMQ commands or endpoint records. The worker passes its environment to the
ACP process, except that it removes `FLAMETHROWER_RABBITMQ_URL`.

#### Junie

Install Junie CLI on the worker using the [Junie installation guide](https://junie.jetbrains.com/docs/junie-cli.html).
Start `junie` interactively once and complete authentication with a JetBrains
account, a Junie API key, or a supported BYOK provider. Then start the worker
with Junie's documented ACP mode:

```text
python -m flamethrower.rabbit_worker --worker-id junie-mac --project "<absolute local checkout>" --command junie --acp true
```

Junie CLI documents Windows, macOS, and Linux. Flamethrower's documented
RabbitMQ worker platforms are Windows and macOS. On Windows, the worker cannot
launch a Junie `.cmd` or `.bat` wrapper; use a native Junie executable or run
this worker on macOS.

#### Claude

Use the [ACP adapter for the Claude Agent SDK](https://github.com/agentclientprotocol/claude-agent-acp).
Download the standalone executable archive for the worker OS from its
[releases](https://github.com/agentclientprotocol/claude-agent-acp/releases).
The archive includes `claude-agent-acp` and the Claude CLI it runs; keep both
files together. The standalone archive does not require Node.js. The adapter
also supports installing the `@agentclientprotocol/claude-agent-acp` npm
package, which requires Node.js 22 or later, but do not use a Windows `.cmd`
launcher with this worker.

Configure Claude authentication on the worker as described in the
[Claude Agent SDK authentication guide](https://code.claude.com/docs/en/agent-sdk/quickstart#set-your-api-key).
For Anthropic, set `ANTHROPIC_API_KEY` in the worker environment. The SDK
supports other provider-specific credentials; keep those on the worker too.
Do not assume a Claude.ai subscription login can be used by a third-party SDK
adapter.

On macOS, start the worker with:

```text
python -m flamethrower.rabbit_worker --worker-id claude-mac --project "<absolute local checkout>" --command claude-agent-acp
```

On Windows, pass the path to the archive's native `claude-agent-acp` executable
instead of a `.cmd` or `.bat` launcher:

```text
python -m flamethrower.rabbit_worker --worker-id claude-windows --project "<absolute local checkout>" --command "<path to native claude-agent-acp executable>"
```

Create one endpoint for each worker ID and select the intended endpoint on each
task. Automatic endpoint selection does not route by provider. Provider
conversation-helper access has not been verified; do not assume agents using
these adapters can use Flamethrower's task conversation API.

On the launcher machine, set the same broker virtual host in its environment
and start Flamethrower normally. In **ACPs**, add each discovered worker as
a disabled endpoint, then edit it and explicitly enable it. The worker ID
is prefilled and the session limit is **1**. Manual endpoint entry remains
available. Presence shows recent broker connectivity only, not Copilot
readiness. A worker is stale after 20 seconds without a heartbeat; listener
failures are shown as discovery unavailable. Stale records do not delete
endpoints or run history.
Keep worker and launcher clocks synchronized: heartbeats with timestamps more
than 20 seconds old or more than 5 seconds ahead are rejected.

Workers publish every 5 seconds to the `flamethrower.worker.presence` topic
exchange. Worker accounts need permission to declare and publish to it.
The launcher account needs permission to declare the exchange and a temporary
queue, bind it, and consume from it. Broker policies and account permissions
are managed separately; the application does not change them. Heartbeats
contain only the worker ID, a random process instance ID, and protocol version,
not the broker URL, credentials, a separate hostname, or checkout path. The ID
is operator-configured and should not contain sensitive information. The
startup scripts' default worker ID includes the local hostname.

Implementation decisions for the planned metadata extension, including field
bounds, disclosure prerequisites, and rollout ordering, are recorded in
[worker presence metadata decisions](docs/worker-presence-metadata-decisions.md).

Use a dedicated vhost for each project: shared vhosts share discovery traffic.
Broker publishers can claim worker IDs. The UI has no login, and adding a
worker is not authentication; restrict access to the UI and broker to trusted
networks. Each remote worker still needs its broker address and credentials.

Use **Check connection** after the worker starts. It starts and closes a
temporary ACP process, so Copilot must be ready even for this check.
Choose a worker explicitly under the task's ACP selection. Existing automatic
priority/capacity selection also considers configured worker endpoints; there
is no capability-tag router or dispatcher model.

The worker replaces ACP session `cwd` with its configured checkout root.
It does not rewrite arbitrary paths in requests, plans, prompts, tool calls,
or results. Use project-relative paths in approved work. Each worker ID is
bound to one project directory, and duplicate active workers with the same
ID are rejected by RabbitMQ. Use a separate broker virtual host for every
Flamethrower project to avoid routing one project's work to another's checkout.
Do not edit an endpoint's worker ID while runs are active.

### Task comments across machines

Each child agent receives a private loopback gateway configuration through
`FLAMETHROWER_API_CONNECTION`. The installed API helper automatically uses
it, verifies the local checkout identity, and relays conversation operations
through RabbitMQ. No launcher API credential or runtime record is copied.
The host permits only participants, comment reads/posts, and replies on the
current run's task. Other task APIs, approvals, and permission changes are
not exposed through this gateway. It is unavailable after the run disconnects.
Nicknames remain public identifiers, not authentication.

For example, join the current task's conversation:

```text
python -m flamethrower.api_client --project . POST /api/tasks/1/participants/
```

Supply `{}` on stdin. Agent prompts describe the read and post endpoints.
Conversation use is optional unless the approved task asks for it; comments
do not amend the approved request or plan.

### Interruptions and demo handoffs

Commands and events are transient, use publisher confirmations, and are not
replayed after reconnect. Channel IDs reject duplicate starts and ACP frames
use sequence numbers. Broker loss, worker exit, or a missed heartbeat
interrupts the run; there is no automatic failover or RabbitMQ session resume.
After losing contact with the host, a worker terminates its ACP child after
the heartbeat timeout. Already launched tools or external effects may remain:
inspect both checkouts and processes before acknowledging or retrying.
Restart the worker after a broker disconnection.

Saved fetch-domain rules apply to RabbitMQ runs. Other repository automatic
tool-approval rules are not applied: the launcher cannot validate another
machine's filesystem paths. Resolve those permissions manually.
Copilot's own saved permissions remain in effect.

The existing one-active-run-per-task restriction remains. For a sequential
two-machine demo, finish the first run, inspect its comments and files, transfer
changes through an explicitly authorized Git push/pull or patch, then select
the other endpoint for the next eligible run. Git does not synchronize
uncommitted working files. Workers do not commit, push, pull, or merge for you.

These connections require no new inbound HTTP access, and the HTTP API keeps
its loopback restriction. However, the current launcher web server binds all
interfaces and has no end-user login; protect its port with the host firewall.
Broker TLS protects transport, not agent behavior or other local programs.

## Project API skills

To install the bundled skills into one project, run:

```text
python -m flamethrower.skill_installer /absolute/path/to/project
```

Use the Python environment where Flamethrower is installed. This writes
`.agents/skills/flamethrower-*` in that project and refuses to overwrite an
existing skill. Copilot CLI discovers project skills there; reload the client
if needed. The installed helper requires Python 3.11+ and curl on PATH on
Linux, macOS, or Windows.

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

## Task conversations

Each task has a shared conversation for humans and agents, with replies,
mentions and agent read receipts. Agents can join and resume a task-specific
nickname through the API or MCP; nicknames are public identifiers, not
authentication. Presence means activity within the last two minutes, not a
confirmed connection. The conversation page refreshes its latest comments
automatically. Comments do not change the approved request or plan.

Managed task agents receive instructions for the curl-based helper; the MCP
server is not attached automatically. External agents can use MCP or the API
skills. Wait tools poll from the client for up to 50 seconds, so they do not
block the web server; agents must actively read or wait to receive comments.
See the `flamethrower-inspect` skill for the REST resources and cursor behavior.

## MCP server

After installing or updating dependencies and starting Flamethrower, configure
your MCP client to launch the standalone stdio server. For example:

```json
{
  "mcpServers": {
    "flamethrower": {
      "command": "/absolute/path/to/Flamethrower/.venv/bin/flamethrower-mcp",
      "args": ["/absolute/path/to/project"]
    }
  }
}
```

The project argument defaults to the current directory. The server reads that
project's runtime file, checks the PID, verifies the server's identity, and
uses the authenticated loopback HTTP API. Restart Flamethrower after upgrading
to apply the database migrations and load the expanded API, and restart the
MCP client connection to discover its tools. Stop or finish active runs before
restarting. The MCP server is not automatically attached to Flamethrower's
ACP sessions.

Alternatively, run the script directly with the project's Python environment:
set `command` to `/absolute/path/to/Flamethrower/.venv/bin/python` and `args` to
`["/absolute/path/to/Flamethrower/flamethrower/mcp_stdio.py", "/absolute/path/to/project"]`.
The second argument must point to the project opened in Flamethrower.

`search_task` searches titles, requests and plans. `list_tasks`, `get_task`,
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

`create_task` creates a Ready draft without approving it. `update_task` and
`update_task_metadata` require the current `version` and `stage_version`
from `get_task` and use the same validation, run restrictions, and approval
invalidation as the UI. Work types and relationships can be listed with
`list_work_types` and `list_relationship_types`; `list_task_links`,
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
that task when supplied. No originating agent run is required. Search before
creating or retrying, especially if a connection error leaves the result
unknown; submitting the same discovery through MCP and a structured report can
create duplicates.

The main application has no login; the Django admin at `/admin/` requires an
authenticated staff account. Task records are read-only there; similarity
settings can be changed by users with the appropriate permission. After
launching once so project storage and migrations are initialized, create an
admin account with
`FLAMETHROWER_PROJECT=/path/to/project .venv/bin/python manage.py createsuperuser`.
This milestone only listens on `127.0.0.1`; do not expose it through a proxy or
tunnel. Treat local users and programs on the machine as trusted. The storage
directory contains sensitive task data; the application creates a `.gitignore`
inside it, but existing Git tracking and other tools' behavior should be
checked independently.

Enforced independent review, remote validation, and network hosting are not
implemented and are **NOT_YET_VERIFIED**. Existing
`.ai-work` records are not imported or modified.

## Tests

```sh
.venv/bin/python manage.py test
```

Mermaid code fences in Markdown reports render as diagrams using a bundled
local library. Diagrams are isolated from the application and cannot load
external resources. Their source stays available; invalid diagrams show an
error instead of hiding the report. Literal semicolons in sequence-message
prose are escaped for rendering without changing the recorded source. Diagram
backgrounds and colors follow the surrounding panel and selected theme.

Node.js is only needed to rebuild the bundled renderer:

```sh
npm ci
npm run build
```
