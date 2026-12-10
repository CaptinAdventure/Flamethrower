# Flamethrower

A personal command center for directing AI coding agents across machines. One
owner reviews requests, plans, changes, and results; tasks and run history are
stored in each project's local `.flamethrower/` database.

## Requirements

- Python 3.11+ and a project checkout.
- A RabbitMQ broker accessible to the launcher and workers.
- An ACP-compatible agent, such as Copilot CLI, installed and signed in on each worker.
- `curl` on worker machines for the API helper.

The web interface has no login and listens on all interfaces. Protect its port
and broker access; agents can execute commands and modify files.

## Quick run

From the Flamethrower checkout, start the UI and a local worker:

```sh
bash ./run-flamethrower-ui.sh /absolute/path/to/project
```

On Windows PowerShell, run:

```powershell
.\Run-FlamethrowerUI.ps1 "C:\path\to\project"
```

Enter the RabbitMQ connection string when prompted, open the printed URL, and
approve the discovered worker under **ACPs**. See the [quick start](Docs/quick-start.md)
for broker setup, additional workers, and the first task.

## Documentation

- [Quick start](Docs/quick-start.md) — installation and first run.
- [Tasks and workflows](Docs/workflow.md) — Epics, Tasks, approvals, and agent runs.
- [RabbitMQ workers](Docs/workers.md) — worker setup, permissions, and recovery.
- [Agent integrations](Docs/integrations.md) — MCP, skills, REST API, and conversations.
- [Administration and security](Docs/administration.md) — storage, access, and upgrades.
- [Tests and development](Docs/testing.md) — test commands and renderer build.
- [Worker presence protocol](Docs/worker-presence-metadata-decisions.md) — metadata and operational details.
