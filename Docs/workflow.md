# Tasks and workflows

Install Python 3.11 or newer, then from this application directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/flamethrower /path/to/project
```

## ACP endpoints

ACP connections use RabbitMQ workers exclusively, including on the launcher
machine. Configure the broker and start a worker as described in
[RabbitMQ workers](workers.md), then add it from the discovered workers under **ACPs**.
Manage endpoints there at runtime: add, edit, enable/disable, prioritize, or delete them.
Direct TCP ACP connections and the `--acp-port` launcher option are no longer
supported. On upgrade, direct endpoints are disabled and their original
addresses are preserved on historical runs. Configure a real worker ID,
enable the endpoint, then check its connection before using it again.
Endpoint CRUD is available to any web user who can reach the application
because it has no end-user login.
Tasks default to **Automatic — highest-priority available ACP**; the lowest numeric
priority is preferred, with endpoint ID as a deterministic tie-breaker. Edit a
task's **Settings → ACP selection and endpoint** to select a specific enabled ACP instead. Each worker endpoint has a
configurable session limit, capped by the worker's advertised limit. Active
and unacknowledged interrupted runs count toward the limit.
Automatic endpoint selection
chooses again for every new run. Concurrent agents can modify the same project files.
ACP status is derived from run history and the last
successful/failed ACP initialization; use **Check connection** on an endpoint's
detail page to refresh it. The detail page links reserved runs and their tasks.
The gear menu's **Credit reporting** page shows month-to-date reported usage.
Approve the request, then generate or enter and approve a plan. The workflow
starts eligible agent runs automatically and displays their activity and
one-time permission requests. The agent can send project content to its
configured provider.

## Task settings and revisions

The task's **Settings** tab separates blocking, abandoning, severity,
and ACP selection. Blocking requires a reason and pauses progress without losing
the current stage or approvals. Abandoning retains history but treats the task
as no longer required by dependents. After unblocking or restoring a task, use
**Continue workflow** to resume. Classification changes preserve workflow state
and approvals; ACP changes apply to future runs without revising the request or plan.

The **Plan** tab has separate **Edit request** and **Edit plan** pages:

- **Send back to architect** approves the revised request, supersedes the old plan
  (retained in approval history), and queues a new Architect run. The new plan
  still requires approval.
- **Approve plan and resume** approves the edited plan immediately and queues
  development, or Epic breakdown for an Epic.

These explicit revision actions require a Ready, unfinished task and no active
or unacknowledged interrupted runs on the task or its Epic children. Revisions
invalidate previous workflow results even if the submitted text is unchanged.
Unfinished Epic children are paused until the revised breakdown is approved.
If no ACP can run the work, the usual visible pending/pause reason applies.
The legacy combined editor and inline request editor retain their existing
request/plan reapproval behavior.

### Task data consistency

Task lifecycle status, approval state (`approval_state`), and workflow stage are
separate concepts. A task may be blocked at any stage without losing approvals.
`status = done` is the authoritative completion value; `finished` is a read-only
property. Completion writes normalize the stage to Finished, and a database
constraint prevents Done/Finished disagreement. Reopening must change both
status and stage. ACP selection is likewise derived: a null
`selected_acp_endpoint` means Automatic; otherwise the selected endpoint is used.
The existing form fields and MCP response keys, including `state`, `finished`,
`version`, and `stage_version`, retain their public meaning.

Revision counters are deliberately separate. `version` is the content/evidence
revision used to invalidate workflow results, not a hash of the current text.
`stage_version` guards workflow/settings edits. `work_cycle` identifies rework
against the same approved content; `indexing_revision` rejects stale background
indexing results, including retries. Their roles are described in model metadata
without changing existing revision tokens.

Migration `0031_task_consistency` preserves approval state, routing, and revision
values while removing the duplicate flags. Ready tasks with legacy completion
evidence become Done. Explicit Blocked, Abandoned, and Non-Accepted statuses are
preserved; contradictory Finished stages are repaired to an approval-appropriate
stage and paused for review. Reversing the migration reconstructs consistent
flags from status and endpoint selection rather than restoring contradictions.

### AI Settings

Each task and Epic has an **AI Settings** tab with a saved model preference.
**Automatic** preserves its existing ACP routing and uses the selected ACP's
default for the run's stage. In the ACP edit page, choose a model or Automatic
for Architect, Breakdown, Developer, Testing, Review and project inquiries.
Automatic there leaves the session's default model unchanged. Project planning
uses the session default. Other task choices are grouped by worker; selecting one
routes future runs to that worker, overriding the separate ACP selection without erasing it.
Switching back to Automatic restores the existing ACP routing.

Saving does not restart work, change the workflow or approvals, or modify
already queued/running runs. Each new run snapshots the preference. The model
defaults of eligible ACPs are also snapshotted for an Automatic run, so a later
edit does not change it even if it is still waiting for a worker.
The model is applied best effort before the first prompt: unavailable or rejected model
choices produce a warning in run activity and the same session continues with
its current/default model. The selected worker must still be enabled and have
capacity. Saving a parent's preference asks whether to propagate it to all child
tasks, only children currently on Automatic, or none, including nested children.
Nothing is saved until this choice is submitted. The same choices apply when
switching back to Automatic; each child retains its own separate ACP routing.

Model choices come from ACP session model configuration options, including
grouped options; no provider/model list is hardcoded. They are refreshed when
runs start or an ACP connection is checked. **Refresh available models** opens
short sessions on enabled, available workers without task prompts, skipping
workers with reserved sessions and reporting offline/unsupported workers.
Cached choices may change; each run checks its own session's advertised models.

## Questions and permissions

When an agent needs clarification, the task waits for a human answer. Supported
ACP form questions and explicitly marked questions appear on the task page; the
answer is sent to the same live session. Each question is shown as its own
section. Choice questions always include **Other, type your own**. A typed
answer is sent in place of a listed choice, so the agent may receive a value
outside its suggested options. An ambiguous response without a
recognized completion signal also waits for review instead of advancing. If an
Architect plan block is malformed, Flamethrower tells the agent why and asks it
to resend the block once; a second rejection waits for review with the reason.
An answer does not approve changes to the request, plan, or tool permissions.
If the application stops while waiting, the original question is cancelled and
the interrupted run requires review. ACP form elicitation is an unstable
protocol feature and depends on the agent supporting it.

Worker permission requests require manual approval unless an enabled
assisted-permission judgment or a saved rule approves them.
For eligible URL requests, choose **Allow once**,
**Always allow &lt;domain&gt;**, or **Deny**. Domain rules apply to the exact host
across tasks and workers in this repository, including any path and port, but
not subdomains or shell commands. Remove saved domains under **Permissions** in the gear menu.
URLs are agent-reported; rules do not enforce redirect destinations.

For eligible shell commands, **Always allow** can save an executable or a more
specific command prefix across tasks. Rules saved from worker runs apply to all
workers; rules saved from local runs remain local. Quoted arguments are
supported; shell expansions (except quoted `$PWD`) and unsupported operators still require manual
approval. Every component of a command joined by `&&`, `||`, or `|` must match a saved
prefix. Executable paths and commands are agent-reported, not independently
verified; allowing an interpreter permits arbitrary code. Remove saved rules
under **Permissions**. When a path-access prompt originates from an eligible
command, saving a prefix also explicitly permits future path-access prompts
from matching commands, including paths outside trusted directories. These
separate path-access rules can be removed independently.

Saved repository paths are not applied to worker runs: the launcher cannot
validate another machine's filesystem paths. Saved MCP-server rules apply across
tasks and workers; the same server name may refer to different tools on different
workers. The `flamethrower` MCP server is allowed by default, including on
workers; its rule can be removed under **Permissions**. Server and tool names are
reported by the agent, not independently verified, and mismatched reported tool
kinds still require separate approval. Copilot's own saved permissions remain in
effect and may allow tools without a prompt. Neither permission handling nor the
worker is a sandbox.

### Brave Mode

**Brave Mode** is a persistent setting on each task in the project's SQLite database.
It can be changed at any time and applies immediately to active runs and to future
runs of that task and all its descendants. New child tasks inherit their parent's
setting. A child can subsequently be changed independently; changing the parent
again updates all its descendants. Project runs have a separate per-run setting
and can enable it at creation or while active. Enabling it
requires confirmation and automatically selects the agent's one-time allow
option for every permission request, regardless of tool, command, path or kind.
This includes pending permission requests, without saving repository-wide rules.
Decisions are recorded in run history. Agents that offer no one-time allow option
still cannot be approved automatically.

Project-run settings do not propagate to work created by a project run.
Turning it off restores normal permission policies for future
decisions; actions already allowed cannot be undone. Questions, request and plan
approvals, workflow gates, cancellation, and gateway authorization are unchanged.
Brave Mode is not a sandbox and can allow destructive commands, sensitive data
access, and network operations without further confirmation.

### Project chat

Open **Project runs** to create and switch chat sessions. Each message starts a
new run with bounded prior conversation as context; reopening a session restores
its transcript. Wait for the current turn to finish, or review and acknowledge
an interruption, before sending another. Run controls, questions and permission
requests appear alongside the chat; run history retains full activity.

Chat can edit existing tasks. Changes persist after interruption, can invalidate
approvals, and may trigger workflow side effects such as waking dependents.
Deleting a session only hides it from chat: its runs, conversation content and
task-change audit remain in run history. This is not privacy erasure.

## Epics and Tasks

New change requests are **Epics**; standalone **Tasks** are also available.
Epics use **Draft → Architect → Breakdown → Implementation → Review →
Finished**; Tasks use **Draft → Architect → Developer → Testing →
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
The Epic displays its child statuses and any valid Developer progress estimates.
During an active Developer run, the task's Next action also shows the estimate
when no action is required. Estimates may be absent and 100% does not mean the
work is complete. After all children are Done or Abandoned, Epic Review
assesses the entire request and plan; there is no separate Epic Testing stage. Abandoned work is not
evidence that the request was implemented. If an Epic gate fails, reconcile
the breakdown to amend or add Tasks before rerunning the Epic gates, or record
an explicit human waiver accepting the failed result and its risks.
Unchanged children retain their progress and evidence. Changed unfinished children
restart at Developer; changed completed children remain Done and create separate
follow-up tasks. Links in the proposal that reference a changed completed child
by ID refer to its follow-up. Review the proposed changes before approving a breakdown.
Conversation messages from managed runs include run identity and status; older
messages without that information cannot establish whether an owner is active.
On upgrade, queued Epic Testing runs are cancelled and idle Epics in Testing
move to Review. Historical runs and gate decisions are retained, as are pauses
and approvals. Executing or interrupted Testing runs are left intact; inspect
and acknowledge interruptions rather than replaying them. Once that work is
resolved, continuing the workflow moves the Epic to Review without another
Testing run. The migration itself does not start Review runs.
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

## Task details and links

Tasks have incrementing numeric IDs, severity (Blocker, Critical, Major, Minor or
Trivial; default Major), a status, and a global display priority. The index lists
top-level Epics and Tasks. Finished and
abandoned tasks appear in a separate list. Select a column heading to sort both
lists, or return to priority order to drag active rows or use their arrow buttons.
A green dot marks a task with an executing agent session on itself or a direct
child, including sessions waiting for permission or an answer; queued runs are
not marked.
Lower priority numbers come first. Reordering is disabled during search or
column sorting; closed tasks and child tasks retain their positions in the global
order. Stage changes preserve priority. This ordering does not change the
scheduler's run-claim order.

The task's Settings tab offers permanent deletion. The confirmation lists the
task and all descendants, their linked tasks, and any runs that must be stopped
or acknowledged first. Deletion removes their database history and links, not
project files; removing a prerequisite can start dependent work. Back up the
database first if the history may be needed.

The work-type removal migration deletes existing types and assignments. Reversing
it restores only the default type, not prior assignments. Previously uploaded
work-type icons remain on disk.

Human-created tasks start Ready; agent-created tasks start Non-Accepted and
must be explicitly set to Ready before advancing. Change status and severity
in the task's Settings tab. Blocked requires a reason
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

## Local suggestions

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

## Workflow progression and gates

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
work is not isolated. New child runs are instructed to coordinate through the
parent Epic's conversation before editing, but conversation is not a lock and
cannot guarantee that agents avoid conflicting changes. An unresolved dependency cannot be added while the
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

Task Testing and Epic Review can use manual evidence, separate Copilot ACP sessions, or
both. When automation pauses at a gate, record a human result and evidence; a
failed or NOT_YET_VERIFIED Task result requires an explicit recorded waiver to
advance. A failed Epic gate can be advanced only by a human waiver with a reason;
the failed result remains in the history. Saving results without advancing is supported. A completed agent
turn does not prove the gate passed. Review sessions use the same configured server: independent
review and read-only enforcement are NOT_YET_VERIFIED. Testing and review
agents can modify files or execute commands; the server is trusted, not
sandboxed. Epic Review receives the child outcomes and gate evidence, not an
obsolete parent Testing result. Legacy standalone Task Review receives its
recorded Testing result, evidence and waiver. This context may be sent to the
agent's provider.
Testing and Review agents are asked for an explicit structured recommendation.
Review agents also provide a visual, evidence-based summary of delivered outcomes
and limitations on the task page, including after completion. This is agent-reported,
not independent proof; older or incomplete reports may not contain a summary.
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

## Scheduling and interruptions

Runs are queued as Pending and dispatched by the `flamethrower` launcher when
an ACP has capacity. Automatically selected ACPs are chosen at dispatch;
explicit selections wait for that ACP. Disabled ACPs and ACPs with a recorded
connection error are skipped until enabled or successfully checked. Pending runs survive launcher restarts.
The worker's advertised session limit and the endpoint's configured limit both
apply; the lower limit is used. A missing, stale, incompatible, or unavailable
worker heartbeat leaves runs pending with an explanation. Running sessions
share the worker's checkout and can interfere with one another; the queues do
not isolate filesystem changes.
New ACP sessions are named `[<task id>:<phase>] <Task title>` when the agent
advertises title support; run activity records the stored title or failure.
On restart, dispatched runs are marked interrupted and pending questions are
cancelled. Sessions are not reattached or replayed. Inspect the worker and
checkout, then acknowledge the interruption before starting another run.
Interrupted turns remain unverified.
The queue is not processed by `manage.py runserver`.

## Project inquiries and architecture

Use **Ask about the project** on the task board for a standalone ACP inquiry.
Its prompt includes non-completed, non-abandoned tasks; the agent can query task
details and links without MCP and can ask human questions using the usual run
controls. Proposed links are recorded for individual human approval or rejection;
they are not created by the task-block protocol until approved. Project inquiries
share ACP capacity, permission handling, history, and interruption handling
with task runs, but do not advance a task workflow. The agent is instructed not
to modify files or directly change tasks; this is not enforced isolation, and
configured ACP/MCP permissions may allow modifications.

For a larger plan, choose **Create and organize work** on the same page. The
agent can inspect existing work and immediately create Epics, child Tasks, and
links or edit existing task content. New work starts Ready, and the agent
approves its request and plan; these agent-recorded approvals may start runs
immediately. It cannot approve existing work, change status, or remove links
through the managed gateway. Editing existing approved content invalidates the
relevant approvals. Existing task revision, active-run, and dependency checks
still apply. Adding children to an Epic in Implementation requires breakdown
reconciliation before they can run; Epic breakdowns reconcile children already
created, potentially editing or abandoning them. Review the run's **Changes
applied** and answer, including existing work it reused. Applied changes remain
if the run is interrupted; inspect them before retrying. Update remote workers
as well as the launcher to use planning-mode task creation and editing.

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

## External and deferred work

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

Task agents can create up to 20 unapproved Draft tasks per run using MCP
`create_deferred_task` or a `FLAMETHROWER_DEFERRED_TASKS` block. MCP drafts are
related to the current task and recorded against the originating run; a supplied
source task must match the current task. Blocks also support prerequisite and
follow-up dependency relationships. Both paths share the same per-run limit.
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
