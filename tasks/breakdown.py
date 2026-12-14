import json
import re
from collections import deque
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from .models import Approval, EpicBreakdownLink, LinkType, Task, TaskLink
from .recommendations import unique_marker_lines

START = "FLAMETHROWER_BREAKDOWN"
END = "END_FLAMETHROWER_BREAKDOWN"
BLOCK = re.compile(r"(?:\A|\n)FLAMETHROWER_BREAKDOWN\r?\n(.*?)\r?\nEND_FLAMETHROWER_BREAKDOWN\s*\Z", re.DOTALL)

EPIC_CHILD_REVISION_PAUSE = "Epic plan changed. Review and reconcile this task after reapproval."
EPIC_PLAN_SEPARATOR = "\n\nEpic approved plan:\n"


def task_guidance(task):
    return task.plan.split(EPIC_PLAN_SEPARATOR, 1)[0]


def scope_changed(task, item):
    return task.request != item["request"].strip() or task_guidance(task) != item["plan"].strip()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key: {key}")
        result[key] = value
    return result


def parse_breakdown(text):
    match = BLOCK.search(text)
    if not match or not unique_marker_lines(text, START, END):
        return None, "A single breakdown block must end the response."
    try:
        data = json.loads(match.group(1), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return None, "Breakdown must contain valid JSON."
    return validate_breakdown(data)


def validate_breakdown(data):
    if not isinstance(data, dict) or set(data) != {"tasks", "links"}:
        return None, "Breakdown must contain tasks and links arrays."
    tasks, links = data["tasks"], data["links"]
    if not isinstance(tasks, list) or not tasks or not isinstance(links, list):
        return None, "Provide at least one task and a links array."
    keys, existing_ids = set(), set()
    for item in tasks:
        if not isinstance(item, dict) or not {"key", "title", "request", "plan"} <= set(item) or set(item) - {"key", "title", "request", "plan", "existing_id"}:
            return None, "Each task needs key, title, request and plan."
        existing_id = item.get("existing_id")
        if existing_id is not None:
            if type(existing_id) is not int or not 0 < existing_id <= 9223372036854775807 or existing_id in existing_ids:
                return None, "Existing task IDs must be unique positive integers."
            existing_ids.add(existing_id)
        if not isinstance(item["key"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", item["key"]) or item["key"] in keys:
            return None, "Task keys must be unique identifiers of at most 40 characters."
        keys.add(item["key"])
        for field, limit in (("title", 200), ("request", 20000), ("plan", 20000)):
            if not isinstance(item[field], str) or not item[field].strip() or len(item[field]) > limit:
                return None, f"Each task {field} must contain 1–{limit} characters."
    edges = set()
    for link in links:
        if not isinstance(link, dict) or set(link) != {"source", "target", "type"}:
            return None, "Each link needs source, target and type."
        source, target = link["source"], link["target"]
        if not isinstance(source, str) or not isinstance(target, str) or source == target:
            return None, "Link endpoints must be distinct task keys or existing IDs prefixed with #."
        if any(value not in keys and (
                not re.fullmatch(r"#[1-9][0-9]{0,18}", value) or int(value[1:]) > 9223372036854775807
        ) for value in (source, target)):
            return None, "A link references an unknown task key or invalid existing ID."
        if link["type"] not in ("blocks", "relates"):
            return None, "Link type must be blocks or relates."
        if link["type"] == "relates":
            source, target = sorted((source, target))
        edge = (source, target, link["type"])
        if edge in edges:
            return None, "Duplicate links are not allowed."
        edges.add(edge)
    return data, ""


def dependency_cycle(source_id, target_id):
    children = {}
    edges = {}
    for child_id, parent_id in Task.objects.filter(parent__kind=Task.Kind.EPIC).values_list("id", "parent_id"):
        children.setdefault(parent_id, []).append(child_id)
        edges.setdefault(child_id, set()).add(parent_id)
    links = list(TaskLink.objects.filter(link_type__is_dependency=True).values_list("source_id", "target_id"))
    links.append((source_id, target_id))
    for source, target in links:
        edges.setdefault(source, set()).add(target)
        edges[source].update(children.get(target, ()))
    indegree = {node: 0 for node in edges}
    for targets in edges.values():
        for target in targets:
            indegree[target] = indegree.get(target, 0) + 1
    ready = deque(node for node, degree in indegree.items() if not degree)
    visited = 0
    while ready:
        node = ready.popleft()
        visited += 1
        for target in edges.get(node, ()):
            indegree[target] -= 1
            if not indegree[target]:
                ready.append(target)
    return visited != len(indegree)


def accept_breakdown(epic, data, run):
    data, error = validate_breakdown(data)
    if error:
        raise ValueError(error)
    with transaction.atomic():
        epic = Task.objects.select_for_update().get(pk=epic.pk)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=epic.pk).update(stage_version=F("stage_version"))
        if (
                epic.kind != Task.Kind.EPIC or epic.stage != Task.Stage.BREAKDOWN
                or epic.approval_state != Task.ApprovalState.PLAN_APPROVED or epic.status != Task.Status.READY
                or epic.version != run.task_version or epic.work_cycle != run.work_cycle
                or run.stage != Task.Stage.BREAKDOWN or run.task_id != epic.pk
                or epic.runs.first().pk != run.pk or run.status != run.Status.COMPLETED
        ):
            raise ValueError("The breakdown is stale.")
        if epic.children.filter(runs__status__in=(*run.ACTIVE, run.Status.INTERRUPTED)).exists():
            raise ValueError("Finish or acknowledge child runs before reconciling the breakdown.")
        types = {kind: LinkType.objects.filter(**query).first() for kind, query in (
            ("blocks", {"is_dependency": True}), ("relates", {"name": "Relates"}),
        )}
        missing_types = {item["type"] for item in data["links"] if types[item["type"]] is None}
        if missing_types:
            raise ValueError(f"Configure the required link types before approving: {', '.join(sorted(missing_types))}.")
        for origin in epic.breakdown_links.select_related("link"):
            link = origin.link
            origin.delete()
            if not link.breakdown_origins.exists():
                link.delete()
        created = {}
        proposed_ids = {}
        previous = {child.pk: child for child in epic.children.select_for_update()}
        kept = set()
        for item in data["tasks"]:
            plan = f"{item['plan'].strip()}{EPIC_PLAN_SEPARATOR}{epic.plan}"
            existing_id = item.get("existing_id")
            original = previous.get(existing_id) if existing_id is not None else None
            if existing_id is not None and original is None:
                raise ValueError(f"Task #{existing_id} is not a child of this epic.")
            if original:
                kept.add(existing_id)
            changed_scope = bool(original and scope_changed(original, item))
            followup = original if changed_scope and original.status == Task.Status.DONE else None
            if existing_id is None or followup:
                if followup:
                    plan += (
                        f"\n\nFollow-up to completed task #{followup.pk}. Preserve its completed work and "
                        "focus on the additional or changed scope."
                    )
                child = Task.objects.create(
                    kind=Task.Kind.TASK, parent=epic, title=item["title"].strip(), request=item["request"].strip(),
                    plan=plan, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
                    selected_acp_endpoint=followup.selected_acp_endpoint if followup else epic.selected_acp_endpoint,
                    **({"work_type": followup.work_type, "severity": followup.severity,
                        "model_endpoint": followup.model_endpoint, "model_id": followup.model_id} if followup else {}),
                )
            else:
                child = original
                from .dependencies import has_running_dependents

                if changed_scope and child.status == Task.Status.ABANDONED and has_running_dependents(child):
                    raise ValueError(f"A dependent of task #{child.pk} is running; stop it before reopening this task.")
                indexing_changed = child.title != item["title"].strip() or child.request != item["request"].strip()
                child.title = item["title"].strip()
                child.stage_version += 1
                if changed_scope:
                    child.request, child.plan = item["request"].strip(), plan
                    child.version += 1
                if indexing_changed:
                    child.relates_indexing = Task.IndexingStatus.PENDING
                    child.indexing_revision += 1
                    child.indexing_error = ""
                    child.embedding = None
                if changed_scope or (child.approval_state == Task.ApprovalState.DRAFT and child.stage == Task.Stage.DRAFT):
                    child.approval_state = Task.ApprovalState.PLAN_APPROVED
                    child.stage = Task.Stage.DEVELOPER
                    child.status = Task.Status.READY
                    child.work_cycle += 1
                if child.automatic_pause_reason == EPIC_CHILD_REVISION_PAUSE:
                    child.automatic_pause_reason = ""
                child.save()
            followup_note = f"Follow-up to completed task #{followup.pk}.\n\n" if followup else ""
            Approval.objects.create(task=child, kind=Approval.Kind.COMBINED, content=(
                f"Approved as part of Epic #{epic.pk} breakdown from run #{run.pk}.\n\n"
                f"{followup_note}Request: {child.request}\n\nPlan: {child.plan}"
            ))
            created[item["key"]] = child
            if existing_id is not None:
                proposed_ids[existing_id] = child
        for child in previous.values():
            if child.pk not in kept and child.status not in (Task.Status.DONE, Task.Status.ABANDONED):
                child.status = Task.Status.ABANDONED
                child.automatic_pause_reason = ""
                child.stage_version += 1
                child.save(update_fields=["status", "automatic_pause_reason", "stage_version", "updated_at"])
                from .dependencies import wake_dependents

                transaction.on_commit(lambda task_id=child.pk: wake_dependents(task_id))
        if TaskLink.objects.filter(link_type__is_dependency=True).exists():
            edge = TaskLink.objects.filter(link_type__is_dependency=True).values_list("source_id", "target_id").first()
            if dependency_cycle(*edge):
                raise ValueError("The breakdown would create a dependency cycle.")
        for item in data["links"]:
            def resolve(value):
                if value in created:
                    return created[value]
                found = proposed_ids.get(int(value[1:])) or Task.objects.filter(pk=int(value[1:])).first()
                if found is None:
                    raise ValueError(f"Linked task {value} no longer exists.")
                return found

            source, target = resolve(item["source"]), resolve(item["target"])
            if not {source.pk, target.pk} & ({epic.pk} | {child.pk for child in created.values()}):
                raise ValueError("Each link must include the epic or a proposed task.")
            if source.pk == target.pk:
                raise ValueError("A task cannot link to itself.")
            link_type = types[item["type"]]
            if not link_type.is_dependency and (source.parent_id == target.pk or target.parent_id == source.pk):
                continue
            if link_type.is_dependency and dependency_cycle(source.pk, target.pk):
                raise ValueError("Dependencies cannot contain a cycle.")
            if item["type"] == "relates" and source.pk > target.pk:
                source, target = target, source
            link, was_created = TaskLink.objects.get_or_create(source=source, target=target, link_type=link_type)
            if was_created or link.breakdown_origins.exists():
                EpicBreakdownLink.objects.get_or_create(epic=epic, link=link)
        Task.objects.filter(pk=epic.pk).update(
            stage=Task.Stage.IMPLEMENTATION, stage_version=F("stage_version") + 1,
            automatic_pause_reason="", updated_at=timezone.now(),
        )
        Approval.objects.create(
            task=epic, kind=Approval.Kind.STAGE,
            content=f"Human approved breakdown from run #{run.pk}.\n\n{json.dumps(data, ensure_ascii=False)}",
        )
        return list(created.values())
