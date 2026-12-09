import json

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from .forms.external_work import ExternalWorkEntryForm, ExternalWorkForm, external_payload
from .models import AgentRun, Approval, ArchitectInvestigation, ExternalWorkRecord, GateDecision, Task


class ExternalWorkConflict(ValueError):
    pass


def validate_external_payload(version, stage_version, payload):
    if not isinstance(payload, dict) or not {"events", "testing"} <= set(payload) or set(payload) - {"events", "testing", "review"}:
        raise ValueError("Provide timeline entries and a Testing result.")
    values = {"version": version, "stage_version": stage_version}
    gate = payload["testing"]
    if not isinstance(gate, dict) or set(gate) != {"result", "evidence", "waiver"} or not all(isinstance(value, str) for value in gate.values()):
        raise ValueError("testing must contain string result, evidence, and waiver fields.")
    values.update({f"testing_{key}": value for key, value in gate.items()})
    form = ExternalWorkForm(values)
    if not form.is_valid():
        raise ValueError(form.errors.as_text())
    events = payload["events"]
    if not isinstance(events, list) or not 1 <= len(events) <= 50:
        raise ValueError("Provide between 1 and 50 timeline entries.")
    normalized = []
    for event in events:
        if (
            not isinstance(event, dict) or not {"stage", "actor", "description"} <= set(event)
            or set(event) - {"stage", "actor", "when", "description", "evidence"}
            or not all(isinstance(value, str) for value in event.values())
        ):
            raise ValueError("Each timeline entry needs stage, actor, description, and optional when and evidence strings.")
        entry = ExternalWorkEntryForm(event)
        if not entry.is_valid():
            raise ValueError(entry.errors.as_text())
        normalized.append(entry.cleaned_data)
    result = external_payload(form, normalized)
    if "review" in payload:
        review = payload["review"]
        if (
            not isinstance(review, dict) or set(review) != {"result", "evidence", "waiver"}
            or not all(isinstance(value, str) for value in review.values())
            or review["result"] not in GateDecision.Result.values
            or not review["evidence"].strip() or len(review["evidence"]) > 10000 or len(review["waiver"]) > 10000
            or (review["result"] in (GateDecision.Result.FAILED, GateDecision.Result.UNVERIFIED) and not review["waiver"].strip())
        ):
            raise ValueError("Invalid optional external Review result.")
        result["review"] = review
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 60000:
            raise ValueError("External work history is too large; keep the combined record under 60000 bytes.")
    return result


def _lock_task(task_id):
    task = Task.objects.select_for_update().get(pk=task_id)
    if connection.vendor == "sqlite":
        Task.objects.filter(pk=task_id).update(stage_version=F("stage_version"))
    return task


def task_has_work_needing_attention(task):
    statuses = (*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)
    return (
        task.runs.filter(status__in=statuses).exists()
        or ArchitectInvestigation.objects.filter(proposal_check__run__task=task, run__status__in=statuses).exists()
    )


def propose_external_work(task_id, version, stage_version, payload, *, submitted_by):
    if submitted_by not in ("human", "mcp"):
        raise ValueError("Invalid external-work submitter.")
    payload = validate_external_payload(version, stage_version, payload)
    with transaction.atomic():
        task = _lock_task(task_id)
        if task.version != version or task.stage_version != stage_version:
            raise ExternalWorkConflict("The task changed. Reload before proposing external work.")
        if task.finished or task.stage == Task.Stage.FINISHED:
            raise ExternalWorkConflict("This task is already finished.")
        return ExternalWorkRecord.objects.create(
            task=task, task_version=task.version, stage_version=task.stage_version, work_cycle=task.work_cycle,
            source_stage=task.stage, source_state=task.state, source_status=task.status,
            submitted_by=submitted_by, payload=payload,
        )


def decide_external_work(record_id, action):
    with transaction.atomic():
        task_id = ExternalWorkRecord.objects.values_list("task_id", flat=True).get(pk=record_id)
        task = _lock_task(task_id)
        record = ExternalWorkRecord.objects.select_for_update().get(pk=record_id, task=task)
        if record.outcome != ExternalWorkRecord.Outcome.PENDING:
            raise ExternalWorkConflict("This external-work proposal was already decided.")
        if action == "reject":
            record.outcome = ExternalWorkRecord.Outcome.REJECTED
        elif action == "accept":
            from .dependencies import execution_block_reason, wake_dependents

            if (
                task.version != record.task_version or task.stage_version != record.stage_version
                or task.work_cycle != record.work_cycle or task.stage != record.source_stage
                or task.state != record.source_state or task.status != record.source_status or task.finished
            ):
                raise ExternalWorkConflict("The task changed since this proposal. Create a new proposal.")
            if task.status not in (Task.Status.READY, Task.Status.NON_ACCEPTED):
                raise ExternalWorkConflict("Set the task to Ready before importing external work.")
            if task.kind == Task.Kind.EPIC:
                raise ExternalWorkConflict("Epic integration gates cannot be replaced by external work.")
            reason = execution_block_reason(task)
            if reason:
                raise ExternalWorkConflict(reason)
            if task_has_work_needing_attention(task):
                raise ExternalWorkConflict("Finish or cancel active runs and acknowledge interruptions before importing external work.")
            changed = Task.objects.filter(
                pk=task.pk, version=record.task_version, stage_version=record.stage_version,
                work_cycle=record.work_cycle, stage=record.source_stage, state=record.source_state,
                status=record.source_status, finished=False,
            ).exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
                stage=Task.Stage.FINISHED, status=Task.Status.DONE, finished=True, blocked_reason="",
                stage_version=F("stage_version") + 1, automatic_pause_reason="", updated_at=timezone.now(),
            )
            if not changed:
                raise ExternalWorkConflict("The task changed or a run needs attention. Reload first.")
            gate = record.payload["testing"]
            GateDecision.objects.create(
                task=task, stage=Task.Stage.TESTING, task_version=task.version, work_cycle=task.work_cycle,
                result=gate["result"], evidence=f"Human-confirmed external report (submitted by {record.submitted_by}):\n{gate['evidence']}",
                waiver=gate["waiver"], advanced=True, recorded_by="human",
            )
            Approval.objects.create(
                task=task, kind=Approval.Kind.FINISH,
                content=(
                    f"Human confirmed external-work record #{record.pk} (submitted by {record.submitted_by}) "
                    f"and marked the task finished from {task.get_stage_display()}. "
                    "This does not create agent runs or approve the request or plan.\n\n"
                    f"Request: {task.title}\n\n{task.request}\n\nPlan:\n{task.plan}"
                ),
            )
            record.outcome = ExternalWorkRecord.Outcome.ACCEPTED
            transaction.on_commit(lambda: wake_dependents(task.pk))
        else:
            raise ValueError("Invalid external-work decision.")
        record.decided_at = timezone.now()
        record.save(update_fields=["outcome", "decided_at"])
    return record
