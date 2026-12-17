---
name: flamethrower-api
description: Use the local Flamethrower project API with curl. Load for every Flamethrower task or workflow API interaction.
---

# Flamethrower API

If reading this file from a Flamethrower web URL, see the [installation guide and complete skill bundle](../) at that URL's parent directory.

Select the exact project opened in Flamethrower. If the intended project is ambiguous, ask the user; never guess based on a port, a different project, or a stale record.
Skills may be installed in a different agent workspace: run the helper from that workspace and pass the exact Flamethrower project path with `--project`. Use
`--project .` only when the current directory is that project. The helper prints the resolved project on stderr, checks the project's runtime record and server identity,
and sends JSON to its loopback API using curl. It requires Python 3.11+ and curl on PATH, on Linux, macOS, or Windows.

Do not read, print, copy, or transmit `.flamethrower/server.json`: it contains a credential. Do not use shell tracing. Do not call another server if this one is
unavailable. A missing project identity proof requires a Flamethrower upgrade and restart; stop rather than bypassing verification.

Use a relative `/api/` URL and an HTTP method. GET and DELETE need no body; POST and PATCH read a JSON object from standard input. For example, from the workspace
containing the installed skills, replace the project path with the exact project open in Flamethrower (works in POSIX shells and PowerShell):

```text
python .agents/skills/flamethrower-api/scripts/flamethrower_api.py --project "/absolute/path/to/flamethrower-project" GET /api/
python .agents/skills/flamethrower-api/scripts/flamethrower_api.py --project "/absolute/path/to/flamethrower-project" GET '/api/tasks/search/?query=export&limit=20'
echo '{"title":"Follow-up","request":"Investigate later"}' | python .agents/skills/flamethrower-api/scripts/flamethrower_api.py --project "/absolute/path/to/flamethrower-project" POST /api/tasks/
```

Use the available Python 3.11+ command if it is named differently, for example `python3` or `py -3.11`. For longer requests, pipe a UTF-8 JSON file into the helper. In
Windows PowerShell, set `$OutputEncoding = [System.Text.UTF8Encoding]::new()` before piping non-ASCII text to a native process. `/api/` lists resources and allowed
methods. URL-encode query values and quote URLs containing `&` in the shell. See the `flamethrower-inspect`, `flamethrower-tasks`, and `flamethrower-workflow` skills for
fields and semantics.

The helper returns JSON on stdout and errors on stderr with nonzero exit status. Respect pagination (`offset`, `has_more`) and truncation markers. On a network or server
error, a mutation's outcome may be unknown: inspect the task or search before retrying; do not blindly repeat creation. Task data and run activity may contain sensitive
project content.

For reusable tooling discoveries, POST `/api/tooling/proposals/` with strings `purpose` (1-200 characters), `command` (script path or command, 1-1000),
`usage` (1-1000), and optional `pitfalls` (at most 1000). No secrets. This records a pending suggestion, not trusted guidance, and never executes the command.
Managed runs can also submit through their gateway; source attribution is automatic. A human reviews entries in Project settings > Tooling.
Identical pending submissions return the existing proposal ID.
