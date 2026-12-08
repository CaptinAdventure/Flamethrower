# Quick start

Flamethrower connects to Agent Client Protocol (ACP) agents through RabbitMQ
workers, including agents on the launcher machine. Each worker starts its own
local Copilot process; no TCP ACP server or SSH tunnel is needed.

## 1. Prepare

You need Python 3.11+, a Flamethrower source checkout, and a project checkout.
On each worker machine, install and sign in to Copilot CLI, and make sure
`curl` is on PATH. Windows workers need a native executable such as
`copilot.exe`, not a `.cmd` or `.bat` launcher.

Use an existing RabbitMQ broker reachable from every machine. Configure a
dedicated virtual host for this project and accounts with access to its queues.
Use TLS (`amqps://`); see [RabbitMQ workers](README.md#rabbitmq-workers)
for broker permissions and certificate requirements.

## 2. Install

Run these commands from the **Flamethrower checkout**, not the project checkout.
Repeat on each machine that will run the launcher or a worker.

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

**Linux or macOS**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

For a worker-only installation without Django or model dependencies, use the
lightweight setup in [RabbitMQ workers](README.md#rabbitmq-workers) instead.

## 3. Start the launcher and a worker

Open two terminals in the Flamethrower checkout, on the same machine or on
different machines. In **each terminal**, activate that machine's virtual
environment and set the broker URL:

**Windows PowerShell**

```powershell
.\.venv\Scripts\Activate.ps1
$env:FLAMETHROWER_RABBITMQ_URL = Read-Host "RabbitMQ URL"
```

**Linux or macOS (POSIX shell)**

```sh
. .venv/bin/activate
printf 'RabbitMQ URL: '
read -r FLAMETHROWER_RABBITMQ_URL
export FLAMETHROWER_RABBITMQ_URL
```

The URL has the form
`amqps://<user>:<password>@<broker>:5671/<project-vhost>`.
URL-encode credential and virtual-host components when needed. Use the same
virtual host in every terminal; accounts may differ. The URL contains secrets:
these prompts display the URL as you type. Do not commit it or share terminal
screenshots containing it.

In the first terminal, start the launcher using that machine's absolute
project path:

```text
flamethrower "<ABSOLUTE_PROJECT_PATH>"
```

Open the printed URL. The launcher applies database migrations automatically.
The web interface has no login and listens on all interfaces; restrict its
port with the host firewall.

In the second terminal, start a worker using its local absolute project path:

```text
python -m flamethrower.rabbit_worker --worker-id worker-1 --project "<ABSOLUTE_PROJECT_PATH>"
```

Keep both terminals open. Stop either process with Ctrl+C.

## 4. Add another worker (optional)

Repeat the worker setup on another machine or in another terminal. Use a
distinct worker ID, such as `worker-2`, and that worker's absolute project
checkout path. Keep its terminal open. Each worker owns its local checkout.
Use project-relative paths in task instructions; workers do not synchronize
files or perform Git handoffs for you.

## 5. Connect and run a task

In the web interface, open **ACPs** and add an endpoint for each worker.
Set its worker ID to the value passed to `--worker-id`, session limit to **1**,
and enable it. Select **Check connection**; this starts a temporary Copilot
process, so Copilot must already be signed in.

Create a task, select its ACP endpoint, and approve its request. Generate or
enter a plan, then approve it to proceed. Resolve permission requests and
questions in the task page.

Task comments work across workers through RabbitMQ without exposing the HTTP
API. Ask agents to use comments in the approved task if coordination is part
of the goal. Only one run can be active per task: complete one run and transfer
any required changes before selecting the other worker for the next run.

When upgrading, old TCP endpoints are disabled and their run history is
preserved. Configure their worker IDs, enable them, and check their connections.
After an interruption, inspect the worker and checkout before acknowledging
the run or retrying; sessions are not resumed automatically.

## Optional: MCP for a separate local Copilot session

Workers and task comments do not require Model Context Protocol (MCP) setup.
To give a separate Copilot session access to the launcher's project API, add
this entry to `~/.copilot/mcp-config.json` on the **launcher machine**:

```json
{
  "mcpServers": {
    "flamethrower": {
      "type": "local",
      "command": "<ABSOLUTE_PATH_TO_FLAMETHROWER_MCP>",
      "args": ["<ABSOLUTE_PATH_TO_PROJECT>"]
    }
  }
}
```

Use `.venv\Scripts\flamethrower-mcp.exe` on Windows or
`.venv/bin/flamethrower-mcp` on Linux or macOS, with an absolute path. Escape Windows
backslashes as `\\` in JSON. Restart that Copilot session after saving and
keep Flamethrower running.
