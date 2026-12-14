# RabbitMQ workers

RabbitMQ endpoints let the launcher use Copilot or Junie on another Windows or macOS
machine without exposing an ACP listener or the HTTP API on that machine.
Workers are the only supported ACP connection type. Workers are trusted and
can execute commands and modify their own checkout; this is not isolation.

Install this updated package in a Python 3.11+ environment on the launcher.
On each worker, either install the package or keep a checkout of this updated
Flamethrower source and install only `aio-pika>=9.5,<10` in its Python environment.
The standalone script and API helper do not require Django or the local model
dependencies. The chosen agent's CLI must be installed and authenticated on each worker.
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

`run-worker.sh`/`Run-Worker.ps1` (worker only) and
`run-flamethrower-ui.sh`/`Run-FlamethrowerUI.ps1` (launcher plus worker) take
the project path as their first argument and run from that folder. They keep
the RabbitMQ URL in the project's git-ignored
`.flamethrower/.amqpconnection`, moving a legacy `.amqpconnection` from the
project root there.

Pass `--rabbit` to a UI startup script (PowerShell also accepts `-Rabbit`) to
create or reuse a project-specific `rabbitmq:4-alpine` Docker container instead
of entering a connection string. Docker must be running. The container uses
generated credentials, listens only on localhost, and remains running after
the script exits. Its connection file is not overwritten if it belongs to a
different broker. This option is for local workers only; use a separately
configured TLS broker for workers on other machines. The script prints the
container name so it can be managed with Docker; removing the container also
removes its broker data.

Experimental assisted permissions are enabled by default for the launcher and
workers. Set `FLAMETHROWER_PERMISSION_JUDGE=0` before starting the launcher or
a worker to disable judging in that process; set it for both to disable the
feature completely. Judge workers share a RabbitMQ work queue and use their Copilot account's
default experimental decision model. A judgment can approve any tool request
at a reported probability of 0.99 or higher; otherwise the request needs
manual approval. It requires a Copilot CLI supporting `--decision` and an
account with access to a decision model. This is not a security boundary.
Restrict broker access to trusted workers: request details may include
sensitive commands or paths, and any authorized judge worker can see them and
return a decision. Failed or expired requests are dead-lettered to
`flamethrower.permission-judge.dead.v1` and retained for up to one hour;
dead-letter delivery is not guaranteed. Disabling the setting does not remove
existing dead letters.

Start a worker from its activated environment (Copilot remains the default):

```text
python -m flamethrower.rabbit_worker --worker-id windows-demo --project "<absolute local checkout>"
```

Workers default to five concurrent sessions. Set `--session-limit N` before
`--command` to choose a different worker hard limit. An endpoint can set a
lower limit in **ACP configurations**; newly approved endpoints default to five,
while existing endpoint limits are preserved.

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

## Junie and Claude workers

Run one worker and configure one endpoint for each provider. Authenticate each
provider on its worker machine before starting its worker. Provider credentials
stay in the worker's environment or provider account; do not put them in
RabbitMQ commands or endpoint records. The worker passes its environment to the
ACP process, except that it removes `FLAMETHROWER_RABBITMQ_URL`.

### Junie

Install Junie CLI on the worker using the [Junie installation guide](https://junie.jetbrains.com/docs/junie-cli.html).
Start `junie` interactively once and complete authentication with a JetBrains
account, a Junie API key, or a supported BYOK provider. Then start the worker
with the Junie preset, which runs `junie --acp true`:

```text
python -m flamethrower.rabbit_worker --worker-id junie-mac --project "<absolute local checkout>" --agent junie
```

The startup scripts also accept an agent choice:

```sh
./run-worker.sh "/absolute/local/checkout" junie-mac junie
```

```powershell
.\Run-Worker.ps1 "C:\local\checkout" junie-windows -Agent junie
```

Use distinct worker IDs for Copilot and Junie when running both. The existing
`--command junie --acp true` override remains supported; `--agent` and
`--command` are alternatives. For a custom executable path or additional Junie
arguments, use `--command` last.

Junie workers do not start the Copilot-specific experimental permission judge,
so Copilot is not a dependency for them. Saved permission rules, manual
approvals, and run Brave Mode still apply. An independently running Copilot
judge can still handle shared judgment requests if enabled on the launcher.
No Junie Brave Mode flag is enabled automatically.

Junie receives the worker's checkout path and per-session Flamethrower MCP
server through standard ACP session initialization. Its advertised model
options are discovered through the existing **AI Settings** flow; model
selection remains best effort and does not restart queued or running work.

Junie CLI documents Windows, macOS, and Linux. Flamethrower's documented
RabbitMQ worker platforms are Windows and macOS. On Windows, the worker cannot
launch a Junie `.cmd` or `.bat` wrapper; use a native Junie executable or run
this worker on macOS.

### Claude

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

Upgrade the worker and launcher together for the session-queue protocol; old
workers must be upgraded before dispatch. Stop or resolve active runs safely
before restarting either component. On the launcher machine, set the same broker
virtual host and start Flamethrower normally. In **ACPs**, explicitly approve and
enable each discovered worker. Manual endpoint entry remains available.
Presence shows recent broker connectivity and advertised capacity, not agent
readiness. A worker is stale after 20 seconds without a heartbeat; listener
failures are shown as discovery unavailable. Stale records do not delete
endpoints or run history.
Keep worker and launcher clocks synchronized: heartbeats with timestamps more
than 20 seconds old or more than 5 seconds ahead are rejected.

Workers publish every 5 seconds to the `flamethrower.worker.presence` topic
exchange. Worker accounts need permission to declare and publish to it.
The launcher account needs permission to declare the exchange and a temporary
queue, bind it, and consume from it. Each session also requires a temporary,
exclusive input queue on the worker and reply queue on the launcher; both sides
must be allowed to publish to the other's queue. Broker policies and account permissions
are managed separately; the application does not change them. Every heartbeat
uses the strict v3 schema and requires a worker ID, random process instance ID,
`session_limit`, `os`, `hostname`, and `project_folder`. The OS is collected
from `platform.system()`, the hostname from `socket.gethostname()`, and the
project folder is the worker's normalized absolute path. Metadata is UTF-8
validated and bounded to 64 bytes for OS, 1,024 bytes for hostname, and 128 KiB
for the project path; the complete heartbeat is limited to 1 MiB. Missing or
invalid metadata prevents the worker from starting. Heartbeats never contain
the broker URL or credentials. The ID is operator-configured and should not
contain sensitive information. The startup scripts' default worker ID includes
the local hostname.

The launcher persists the last accepted metadata with worker presence,
including after a worker goes offline. Hostnames and absolute paths can expose
machine names, usernames, and checkout layout. The ACP UI has no end-user
login, and broker publishers can spoof worker IDs and metadata: treat all
reported values as untrusted, not as identity. Restrict access to the broker
exchange, ACP UI, and project database to parties authorized to see this
information. Never use reported metadata for routing, authorization, or
filesystem access.

Deploy the matching v3 launcher and workers as a coordinated upgrade.
Launcher startup applies database migrations before starting the presence
listener; do not start the listener against a database missing the metadata
migration. Upgrade the launcher and its migration before, or in the same
controlled maintenance window as, all workers. There is no version negotiation
or compatibility fallback: v1, v2, and incomplete v3 heartbeats are rejected,
so a mismatched launcher/worker deployment can stop worker discovery. See
[worker presence metadata decisions](worker-presence-metadata-decisions.md)
for protocol limits, disclosure considerations, and operational details.

Use a dedicated vhost for each project: shared vhosts share discovery traffic.
Broker publishers can claim worker IDs. The UI has no login, and adding a
worker is not authentication; restrict access to the UI and broker to trusted
networks. Each remote worker still needs its broker address and credentials.

Approving a discovered worker checks its connection and advertised models. Use
**Check connection** to retry if the worker was unavailable or to refresh its
models later. The check starts and closes a temporary ACP process, so the
chosen agent must be ready even for this check.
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

## Task access across machines

Each child agent receives a private loopback gateway configuration through
`FLAMETHROWER_API_CONNECTION`. The installed API helper automatically uses
it, verifies the local checkout identity, and relays permitted operations
through RabbitMQ. No launcher API credential or runtime record is copied.
Active runs can search and read tasks across the project, including plans,
unapproved Architect proposals, links, runs, decisions, and conversations.
They can join and write conversations on any task and use `get_running_tasks`
or `GET /api/tasks/running/` to discover executing work. The results are a
snapshot, not a file lock; other task
mutations, approvals, and permission changes are not exposed through this
gateway. It is unavailable after the run disconnects.
Nicknames remain public identifiers, not authentication.

For example, join the current task's conversation:

```text
python -m flamethrower.api_client --project . POST /api/tasks/1/participants/
```

Supply `{}` on stdin. Agent prompts describe the read and post endpoints.
Epic children are instructed to use the parent Epic's conversation to coordinate;
other conversation use is optional unless the approved task asks for it. Comments
do not amend the approved request or plan. These instructions apply to newly
created runs; already-created runs retain their original prompts.

## Interruptions and demo handoffs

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
