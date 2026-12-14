# Quick start

Flamethrower connects to Agent Client Protocol (ACP) agents through RabbitMQ
workers, including agents on the launcher machine. Each worker starts its own
local Copilot process; no TCP ACP server or SSH tunnel is needed.

## 1. Prepare

You need Python 3.11+, a Flamethrower source checkout, and a project checkout.
Make sure `python` is on PATH on Windows, or `python3` on Linux or macOS.
On each worker machine, install and sign in to Copilot CLI, and make sure
`curl` is on PATH. Windows workers need a native executable such as
`copilot.exe`, not a `.cmd` or `.bat` launcher.

For a local-only setup, install and start Docker; the startup scripts can
create a RabbitMQ container automatically. For multiple machines, use an
existing RabbitMQ broker reachable from every machine. Configure a
dedicated virtual host for this project and accounts with access to its queues.
Use TLS (`amqps://`); see [RabbitMQ workers](workers.md)
for broker permissions and certificate requirements.

## 2. Start the UI and a local worker

Run the script from the **Flamethrower checkout**. Pass your project path as
the first argument:

**Windows PowerShell**

```powershell
.\Run-FlamethrowerUI.ps1 "C:\path\to\project"
```

**Linux or macOS**

```bash
bash ./run-flamethrower-ui.sh "/path/to/project"
```

For a local Docker broker, add `--rabbit` on either platform (PowerShell also
accepts `-Rabbit`):

```text
bash ./run-flamethrower-ui.sh --rabbit "/path/to/project"
.\Run-FlamethrowerUI.ps1 --rabbit "C:\path\to\project"
```

Docker must be running and able to obtain the `rabbitmq:4-alpine` image. The
UI scripts create or reuse a
project-specific container, wait for it to accept connections, and save its
generated credentials in `.flamethrower/.amqpconnection`. The broker binds to
localhost only and cannot serve remote workers. It remains running when the
script exits. If a different connection file already exists, preserve or remove
it before using this flag; the script will not overwrite it. Docker container
configuration also contains the broker credentials.

The script creates `.venv` if needed and installs Flamethrower if its import
check fails. You do not need to activate the environment. If you omit the
project argument, it uses your current working directory, not the script's
directory.

Both UI scripts apply pending migrations to the selected project's database
before starting the worker or UI. A migration failure aborts startup. Migrations
use the application lock, so stop an existing instance for that project first.
Direct launcher startup also applies migrations before serving requests.

Without `--rabbit`, enter the RabbitMQ connection string when prompted on the first run.
The URL has the form
`amqps://<user>:<password>@<broker>:5671/<project-vhost>`.
URL-encode credential and virtual-host components when needed. Use the same
virtual host for the launcher and every worker; accounts may differ.
Both scripts reuse `.flamethrower/.amqpconnection` in the project checkout.
Remove that file to enter a different URL on the next run.

**Protect the connection string:** the prompt displays it as you type, and
`.flamethrower/.amqpconnection` stores it in plain text. The file is
Git-ignored, but you must restrict access to it. Do not commit it or share
screenshots containing it.

Open the printed URL. The launcher applies database migrations automatically.
The web interface has no login and listens on all interfaces; restrict its
port with the host firewall. Both UI scripts enable `--lan` automatically for
local-network access. Direct launches accept localhost hostnames only unless
you enable `--lan`:

```bash
.venv/bin/flamethrower "/path/to/project" --lan
```

On Windows, use `.venv\Scripts\flamethrower.exe` instead. Other machines can
open `http://<launcher-machine-LAN-IP>:<printed-port>/`. Allow that port through
the host firewall if necessary. `--lan` accepts any host address; there is no
login, so anyone who can reach the port can operate the application. Do not
forward the port to the internet. The flag affects only that launcher process.

The script also starts a worker for the same project, with ID
`worker-<lowercase-hostname>`, and prints its ID. Keep the terminal open.
Stop the launcher with Ctrl+C; the script stops its worker when it exits.

## 3. Add another worker (optional)

On another machine or in another terminal, run the worker script from that
machine's Flamethrower checkout:

**Windows PowerShell**

```powershell
.\Run-Worker.ps1 "C:\path\to\project" worker-2
```

**Linux or macOS**

```bash
bash ./run-worker.sh "/path/to/project" worker-2
```

The worker script uses the same environment setup as the UI script. On a
remote machine, provide the broker URL there; the saved connection string is
local to that checkout. Its first argument defaults to the current working
directory. Its optional second argument is the worker ID, which defaults to
`worker-<lowercase-hostname>`. Use a distinct ID for each worker, including
the worker started by the UI script.

Keep the terminal open; stop the worker with Ctrl+C.
Each worker owns its local checkout.
Use project-relative paths in task instructions; workers do not synchronize
files or perform Git handoffs for you.

For a worker-only installation without Django or model dependencies, use the
lightweight setup in [RabbitMQ workers](workers.md) instead.

## 4. Connect and run a task

In the web interface, open **ACPs** and add each discovered worker. The approved
endpoint is enabled and defaults to five sessions; the worker's advertised
limit also applies. Discovery shows recent broker connectivity, not Copilot
readiness. Select **Check connection**; this starts a temporary Copilot process,
so Copilot must already be signed in.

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
      "command": "<ABSOLUTE_PATH_TO_FLAMETHROWER_MCP>"
    }
  }
}
```

Use `.venv\Scripts\flamethrower-mcp.exe` on Windows or
`.venv/bin/flamethrower-mcp` on Linux or macOS, with an absolute path. Escape Windows
backslashes as `\\` in JSON. Start the Copilot session in the project opened
in Flamethrower; the MCP server uses its working directory to find that
project. Restart or reload the MCP connection after saving and keep
Flamethrower running.
