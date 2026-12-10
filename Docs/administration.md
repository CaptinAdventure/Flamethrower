# Administration and security

## Launcher and project storage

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

## Administration

The main application has no login; the Django admin at `/admin/` requires an
authenticated staff account. Task records are read-only there; similarity
settings can be changed by users with the appropriate permission. After
launching once so project storage and migrations are initialized, create an
admin account with
`FLAMETHROWER_PROJECT=/path/to/project .venv/bin/python manage.py createsuperuser`.
The local API accepts only loopback connections; the web interface binds all
interfaces. Protect its port with a firewall and do not expose it through a
proxy or tunnel. Treat local users and programs on the machine as trusted. The storage
directory contains sensitive task data; the application creates a `.gitignore`
inside it, but existing Git tracking and other tools' behavior should be
checked independently.

## Database maintenance

The **Database** settings page reports the SQLite file and sidecar sizes,
page usage, journal mode, and auto-vacuum setting. Its manual Optimize action
runs `PRAGMA optimize`; Compact runs `VACUUM`. These operations can block
database activity, and compaction needs temporary disk space. Take a consistent
backup first: stop all database users before copying the files, or use SQLite's
backup API while they are running. Do not copy only the main file of a live
WAL-mode database.

History cleanup is manual and requires a preview and confirmation. The default
minimum age is 10 days. Eligible runs are aged by finish time; approvals, gate
decisions, and link history by creation time. Deleting a run also removes its
events, usage, and other associated records, including records newer than the
cutoff. Some retained records lose their run references. Credit reports change
when usage records are removed. Active and interrupted runs, their tasks'
decisions, current workflow records, unresolved requests, and architect
investigations are protected. Tasks, current links, conversation, and external
work remain. Cleanup does not itself compact the database. Preview again if
eligible records change before confirmation.

Enforced independent review, remote validation, and network hosting are not
implemented and are **NOT_YET_VERIFIED**. Existing
`.ai-work` records are not imported or modified.
