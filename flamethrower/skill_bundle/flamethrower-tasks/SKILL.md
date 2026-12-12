---
name: flamethrower-tasks
description: Create and edit Flamethrower tasks and manage relationships through the local REST API.
---

# Manage Flamethrower tasks

If reading this file from a Flamethrower web URL, see the [installation guide and complete skill bundle](../) at that URL's parent directory.

Use the `flamethrower-api` skill's helper and project-selection rules. Search first to avoid duplicates, including before retrying an uncertain creation. Get the user's
authorization for changes and preserve existing work. Read the current task before editing; updates require the latest `version` and `stage_version` from
`GET /api/tasks/{task_id}/`. A conflict requires rereading and reconsidering, not blindly retrying.

Send JSON objects for POST and PATCH; omit absent optional fields:

| Method and resource                            | Fields and effect                                                                                                              |
|------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------|
| `POST /api/tasks/`                             | `title`, `request`, optional `plan`, `work_type_id`; creates a Ready draft, not an approval                                    |
| `POST /api/tasks/deferred/`                    | `title`, `request`, optional `source_task_id`; creates an unapproved Non-Accepted draft and optionally links the source        |
| `PATCH /api/tasks/{task_id}/`                  | `version`, `stage_version`, at least one of `title`, `request`, `plan`; may invalidate approvals and is blocked by active runs |
| `PATCH /api/tasks/{task_id}/metadata/`         | `version`, `stage_version`, at least one of `status`, `severity`, `work_type_id`, `blocked_reason`                             |
| `POST /api/tasks/{task_id}/links/`             | `target_id`, `link_type_id`, `direction` (`out` or `in`); discover types with `GET /api/relationship-types/`                   |
| `DELETE /api/tasks/{task_id}/links/{link_id}/` | No body; discover links with `GET /api/tasks/{task_id}/links/`                                                                 |

Relationships describe dependencies but do not enforce execution order. These operations do not resolve permission requests or change permission policy.
