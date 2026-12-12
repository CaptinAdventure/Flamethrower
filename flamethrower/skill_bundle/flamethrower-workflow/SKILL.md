---
name: flamethrower-workflow
description: Record Flamethrower workflow decisions and propose externally completed work through the local REST API.
---

# Flamethrower workflow decisions

If reading this file from a Flamethrower web URL, see the [installation guide and complete skill bundle](../) at that URL's parent directory.

Use the `flamethrower-api` skill's helper and project-selection rules. These operations can change workflow state or start agent runs. Obtain explicit user authorization
for the particular decision; do not assume a general request to inspect or edit tasks authorizes approval. They are attributed to the MCP agent, not a human, even when
called via HTTP. Existing automatic tool-approval policies still apply.

Fetch `GET /api/tasks/{task_id}/` immediately before a decision and use its current `version` and `stage_version`. Send JSON objects to these POST resources:

| Resource                                          | Required fields and effect                                                                                                                                                             |
|---------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `/api/tasks/{task_id}/request-approval/`          | `version`, `stage_version`; may start Architect                                                                                                                                        |
| `/api/tasks/{task_id}/plan-approval/`             | `version`, `stage_version`; may start Developer                                                                                                                                        |
| `/api/tasks/{task_id}/architect-plan-acceptance/` | `version`, `stage_version`, `run_id`, `report_hash` from the exact current Architect proposal; may start Developer                                                                     |
| `/api/tasks/{task_id}/gate-decisions/`            | `version`, `stage_version`, `result` (`passed`, `failed`, `unverified`), `evidence`, `action` (`save`, `advance`), optional `waiver`; advancing failed or unverified requires a waiver |
| `/api/tasks/{task_id}/external-work-proposals/`   | `version`, `stage_version`, `events`, `testing`; submits a proposal for human confirmation, never completes the task directly                                                          |

For external work, `events` is an ordered array of objects with `stage` (`planning`, `architect`, `developer`, `testing`, `review`, `finished`, or `other`), `actor`,
`description`, and optional `when` and `evidence`. `testing` is an object with `result` (`passed`, `failed`, `unverified`), `evidence`, and `waiver`; a failed or
unverified result requires a nonempty waiver. Report only checks and evidence actually performed; do not invent human approval or a passed result. A human must review the
returned `review_url` before the proposal takes effect.

Do not use these operations to bypass revision checks, permissions, or human confirmation. The API does not expose permission approvals, allowlist changes, direct run
start/cancellation, or external-work confirmation.
