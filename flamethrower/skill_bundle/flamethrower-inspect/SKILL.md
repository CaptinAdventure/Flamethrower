---
name: flamethrower-inspect
description: Search and inspect Flamethrower tasks, relationships, agent runs, evidence, and proposals using the local REST API.
---

# Inspect Flamethrower

Use the `flamethrower-api` skill's helper and project-selection rules. All paths below are GET requests. Replace `{task_id}` and other placeholders with IDs. Parameters marked `?` are optional query parameters; omit absent values. Lists accept `limit?` (1-100) and `offset?` (default 0); follow `has_more`.

| Resource | Query parameters and purpose |
|---|---|
| `/api/` | Discover resources and methods |
| `/api/tasks/` | `status?`, `stage?`, pagination |
| `/api/tasks/search/` | `query` (1-200 characters), pagination; searches titles, requests and plans |
| `/api/tasks/{task_id}/` | Task, versions, recent runs, decisions, links, current Architect proposal |
| `/api/tasks/{task_id}/text/` | `field` (`request`, `plan`, `blocked_reason`, `pause_reason`, `architect_proposal`), `limit?`, `offset?` |
| `/api/tasks/{task_id}/runs/` | Pagination |
| `/api/tasks/{task_id}/runs/{run_id}/` | Pagination for event previews; accepts task runs and sub-analyst runs linked to this task |
| `/api/tasks/{task_id}/runs/{run_id}/error/` | `limit?`, `offset?` |
| `/api/tasks/{task_id}/runs/{run_id}/events/{event_id}/` | `limit?`, `offset?` |
| `/api/tasks/{task_id}/decisions/` | Pagination; approval and transition history with content previews |
| `/api/tasks/{task_id}/decisions/{decision_id}/` | `limit?`, `offset?`; full approval or transition record |
| `/api/tasks/{task_id}/gate-decisions/` | Pagination; Testing and Review decisions |
| `/api/tasks/{task_id}/gate-decisions/{decision_id}/` | `field` (`evidence` or `waiver`), `limit?`, `offset?` |
| `/api/tasks/{task_id}/architect-checks/` | `run_id?`, pagination; current and historical Architect checks |
| `/api/tasks/{task_id}/architect-checks/{check_id}/` | Check and question/context previews |
| `/api/tasks/{task_id}/architect-checks/{check_id}/decisions/` | Pagination; human notes and resolve/reopen decisions |
| `/api/tasks/{task_id}/architect-checks/{check_id}/investigations/` | Pagination; sub-analyst runs, statuses and human direction previews |
| `/api/tasks/{task_id}/architect-checks/{check_id}/text/` | `field`, `limit?`, `offset?`; see fields below |
| `/api/tasks/{task_id}/similar-tasks/` | Pagination; includes indexing status |
| `/api/relationship-types/` | Pagination; IDs and outward/inward descriptions |
| `/api/work-types/` | Pagination |
| `/api/tasks/{task_id}/links/` | Pagination |

For check text, `field` is `question`, `context`, `decision_note` (also provide `decision_id`), `investigation_direction`, or `investigation_answer` (both require the investigation's `run_id`). The answer is empty until a completed answer exists and is agent-reported, not independently verified. Use the same task and sub-analyst run IDs with the run endpoints to inspect its activity, including recorded human answers. Task decision attribution is recorded in its content when available; do not infer an actor when absent. Gate decisions separately include `recorded_by` and `automatic`.

Text reads page by character offsets (limit up to 20,000); other lists page by item. Read truncated content before making decisions, and compare task versions or proposal hashes across pages if content may have changed.
