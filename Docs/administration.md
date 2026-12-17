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

Task request and conversation screenshots are normalized to PNG and stored
under `.flamethrower/media/task-attachments/` with generated filenames. Images
must be BMP, GIF, JPEG, PNG, or WebP, with both the upload and normalized PNG
limited to 5 MiB and the source image limited to 20 million pixels.
They are not served from a public media directory: browser reads are scoped to the
task in the URL, and worker/MCP reads require the local API credential and a
task-scoped attachment ID. The web interface itself has no login, so its
network access must remain protected as described above. Files remain until a
screenshot is replaced or removed, its comment is deleted, or its task (and
conversation) is deleted. Run-history cleanup does not remove screenshots;
there is no age-based attachment cleanup.

The composer appends area and fallback descriptions in a `[Screenshot notes]`
block. Keep its markers intact so replacing or removing a request screenshot
also removes its obsolete notes; text-only edits preserve them. Older unmarked
descriptions are preserved and must be edited manually. Replacing an image
clears the composer's area and fallback descriptions. When the no-vision option
is selected, a non-whitespace text description is required before submission.

For ACPs that cannot receive MCP image content, the staging tool writes a
temporary PNG in an ignored `.flamethrower-images-*` directory in the worker
workspace. The worker removes this session directory on normal session
shutdown. A crash or forced termination can leave it behind; after confirming
the corresponding worker session has stopped, remove the directory manually.
Protect worker workspaces and do not commit staged screenshots. Only a
vision-capable ACP/model can interpret them; otherwise provide a text description.

## Project tooling

Open **Settings > Project settings > Tooling** to maintain a compact guide of
approved build/run commands, reusable harness paths, artifact locations and
known pitfalls. Prefer project-relative paths and identify worker-specific
requirements. Link to longer documentation instead of copying it; the guide
is limited to 4000 characters and can be cleared to stop including it.

The guide is trusted project-owner guidance, included in the recorded initial
prompt of each new task, project-chat and Architect investigation run. Existing
runs keep their original snapshot. It is sent to the ACP agent and its provider;
do not include secrets. It does not expand task scope, grant permissions or
prove that checks passed. Agents cannot update the trusted guide directly.
Developer prompts prefer reusing compatible tooling without repeated full
inspection and preserving reusable helpers separately from disposable outputs.

Agents can submit `propose_tooling` suggestions through MCP or
`POST /api/tooling/proposals/`. Pending suggestions appear below the guide, with
their source run when available. Edit and approve an entry to append it to the
current guide, or reject it without changing trusted guidance. Approval cannot
exceed the guide's 4000-character limit and never executes the proposed command.
Repeated identical pending submissions reuse the same proposal. Decisions and
the approved text are retained even if source run history is later removed.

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
