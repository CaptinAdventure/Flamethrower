import hashlib
import json
import shlex
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .activity import tool_call_summary
from .board import child_runs_prefetch, mark_executing
from .planning import current_architect_proposal
from ..acp import pending_capacity, task_acp_state
from ..agent import protected_read_directories
from ..architect_checks import checks_for_display
from ..automation import workflow_action_blocked, workflow_continue_block_reason
from ..command_permissions import command_tokens, reported_command_path_commands, reported_commands
from ..developer_progress import developer_progress
from ..forms import ArchitectRefinementForm, GateDecisionForm, RecommendationForm, ReworkForm, StageForm
from ..mcp_permissions import reported_mcp_kind_mismatch, reported_mcp_tool
from ..models import AgentRun, RepositorySettings, Task, TaskLinkEvent
from ..network_permissions import reported_fetch_domain
from ..questions import QuestionForm, is_completion_review
from ..recommendations import final_agent_report, format_architect_plan, parse_no_work, recommendation_evidence
from ..similarity import settings_instance, suggestions


def task_link_context(task, *, manage_links=False):
    linked_tasks = [
                       {"link": link, "description": link.link_type.outward_description, "other": link.target}
                       for link in task.outgoing_links.select_related("link_type", "target").order_by("link_type__name", "target__title", "target_id")
                   ] + [
                       {"link": link, "description": link.link_type.inward_description, "other": link.source}
                       for link in task.incoming_links.select_related("link_type", "source").order_by("link_type__name", "source__title", "source_id")
                   ]
    mark_executing(item["other"] for item in linked_tasks)
    linked_task_groups = {}
    for item in linked_tasks:
        item["actions"] = [{
            "url": reverse("remove_task_link", args=[task.pk, item["link"].pk]),
            "label": f"Unlink task #{item['other'].pk}",
            "icon": "remove",
            "style": "danger",
            "hide_popover": True,
            "fields": {} if manage_links else {"return_to": "detail"},
        }]
        linked_task_groups.setdefault(item["description"], []).append(item)
    link_history = []
    for event in TaskLinkEvent.objects.filter(Q(source=task) | Q(target=task)).select_related("source", "target")[:50]:
        outgoing = event.source_id == task.pk
        link_history.append({
            "event": event,
            "description": event.outward_description if outgoing else event.inward_description,
            "other": event.target if outgoing else event.source,
            "title": event.target_title if outgoing else event.source_title,
        })
    return {"linked_tasks": linked_tasks, "linked_task_groups": linked_task_groups, "link_history": link_history}


def suggestion_rows(task):
    rows = suggestions(task, settings_instance())
    mark_executing(row["task"] for row in rows)
    for row in rows:
        candidate = row["task"]
        url = reverse("review_suggestion", args=[task.pk, candidate.pk])
        fields = {"task_revision": task.indexing_revision, "candidate_revision": candidate.indexing_revision}
        row["actions"] = [
            {"url": url, "label": f"Link task #{candidate.pk} as relates", "icon": "check",
             "style": "accept", "fields": fields, "name": "action", "value": "accept"},
            {"url": url, "label": f"Dismiss suggestion #{candidate.pk}", "icon": "remove",
             "style": "danger", "fields": fields, "name": "action", "value": "dismiss"},
        ]
    return rows


def run_attention_context(current_run, question_form=None, question_form_question_id=None):
    permission = None
    question = None
    directory_approval_option = None
    directory_approval_paths = []
    directory_approval_enabled = False
    command_approval_commands = []
    command_approval_path_access = False
    mcp_approval_tool = None
    fallback_response = None
    fallback_response_truncated = False
    fallback_run_url = ""
    fallback_review = False
    if current_run and current_run.status in AgentRun.ACTIVE:
        question = current_run.questions.filter(outcome="pending").order_by("id").first()
        if question_form is not None and (not question or question.pk != question_form_question_id):
            question_form = None
        if question and not current_run.cancel_requested and question_form is None:
            question_form = QuestionForm(question.schema, prefix="answer")
        if question and is_completion_review(question):
            fallback_review = True
            events = list(current_run.events.filter(created_at__lte=question.created_at))
            boundary = next((
                index for index in range(len(events) - 1, -1, -1)
                if events[index].kind in ("human answer", "task protocol")
            ), -1)
            events = events[boundary + 1:]
            last_message = next((index for index in range(len(events) - 1, -1, -1) if events[index].kind == "message"), None)
            text = final_agent_report(events[:last_message + 1])["text"] if last_message is not None else ""
            fallback_response_truncated = len(text) > 20000
            fallback_response = text[:20000]
            fallback_run_url = (
                reverse("run_activity", args=[current_run.task_id, current_run.pk]) if current_run.task_id
                else reverse("project_run_detail", args=[current_run.pk])
            )
        permission = current_run.permissions.filter(resolved=False).order_by("-id").first()
        if permission and not current_run.cancel_requested:
            directory_approval_option = next((
                option for option in permission.options
                if option.get("kind") == "allow_once"
                   and isinstance(option.get("optionId"), str) and option["optionId"]
            ), None)
            if directory_approval_option:
                repository_settings = RepositorySettings.objects.get(pk=1)
                directory_approval_paths = protected_read_directories(
                    permission.tool_call, repository_settings.safe_read_paths,
                )
                directory_approval_enabled = repository_settings.allow_safe_operations
                commands = reported_commands(permission.tool_call)
                if not commands:
                    commands = reported_command_path_commands(permission.tool_call)
                    command_approval_path_access = bool(commands)
                if commands:
                    command_approval_commands = [{
                        "display": shlex.join(command),
                        "executable": command[0],
                        "prefix": " ".join(command) if command_tokens(" ".join(command)) == command else command[0],
                    } for command in commands]
                mcp_approval_tool = reported_mcp_tool(permission.tool_call)
    return {
        "permission": permission,
        "question": question if current_run and not current_run.cancel_requested else None,
        "question_form": question_form,
        "fallback_response": fallback_response,
        "fallback_response_truncated": fallback_response_truncated,
        "fallback_run_url": fallback_run_url,
        "fallback_review": fallback_review,
        "mcp_approval_tool": mcp_approval_tool,
        "fetch_approval_domain": reported_fetch_domain(permission.tool_call) if permission and directory_approval_option and not current_run.cancel_requested else None,
        "mcp_kind_mismatch": reported_mcp_kind_mismatch(permission.tool_call) if mcp_approval_tool else None,
        "directory_approval_option": directory_approval_option,
        "directory_approval_paths": directory_approval_paths,
        "directory_approval_enabled": directory_approval_enabled,
        "command_approval_commands": command_approval_commands,
        "command_approval_path_access": command_approval_path_access,
        "command_approval_worker": bool(current_run and current_run.acp_endpoint_id),
        "permission_summary": tool_call_summary(permission.tool_call) if permission else None,
        "permission_details": json.dumps(permission.tool_call, indent=2, ensure_ascii=False) if permission else "",
    }


EPIC_LANES = (
    ("waiting", "Waiting"),
    ("planning", "Planning"),
    ("development", "Development"),
    ("testing", "Testing"),
    ("done", "Done"),
)


def _child_lane(child):
    if child.status in (Task.Status.DONE, Task.Status.ABANDONED):
        return "done"
    if child.status != Task.Status.READY or child.dependency_reason:
        return "waiting"
    if child.stage in (Task.Stage.DRAFT, Task.Stage.ARCHITECT):
        return "planning"
    if child.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
        return "testing"
    return "development"


def _epic_swimlanes(children, progress):
    """Group an epic's children into status lanes with their attention and live run state."""
    from .board import child_attention

    lanes = {key: {"key": key, "label": label, "children": []} for key, label in EPIC_LANES}
    for child in children:
        run = next(iter(child.runs.all()), None)
        lanes[_child_lane(child)]["children"].append({
            "task": child,
            "attention": child_attention(child),
            "run_status": run.get_status_display() if run and run.status in AgentRun.ACTIVE else "",
            "developer_progress": progress.get(child.pk),
        })
    return list(lanes.values())


def _workflow_steps(task):
    stages = [
        (Task.Stage.DRAFT, "Draft"),
        (Task.Stage.ARCHITECT, "Architect"),
        *(([(Task.Stage.BREAKDOWN, "Breakdown"), (Task.Stage.IMPLEMENTATION, "Implementation")]
           if task.kind == Task.Kind.EPIC else [(Task.Stage.DEVELOPER, "Dev")])),
        *(([(Task.Stage.TESTING, "Testing")] if task.kind == Task.Kind.TASK else
           [(Task.Stage.TESTING, "Testing (legacy)")] if task.stage == Task.Stage.TESTING else [])),
        *(([(Task.Stage.REVIEW, "Review")] if task.kind == Task.Kind.EPIC or task.stage == Task.Stage.REVIEW else [])),
        (Task.Stage.FINISHED, "Done"),
    ]
    current_stage_index = next(i for i, (stage, _) in enumerate(stages) if stage == task.stage)
    return [
        {
            "key": stage,
            "label": label,
            "current": i == current_stage_index,
            "complete": i < current_stage_index,
            "next": i == current_stage_index + 1 and not task.finished,
        }
        for i, (stage, label) in enumerate(stages)
    ]


def _architect_context(task, stage_initial, architect_refinement_form):
    architect_proposal = None
    architect_form = None
    proposal = current_architect_proposal(task) if task.stage == Task.Stage.ARCHITECT else None
    if proposal:
        architect_proposal = proposal["plan"]
        if proposal["structured"] and proposal["checks"] and len(proposal["checks"]) == len(proposal["structured"]["unverified"]):
            architect_proposal = format_architect_plan({**proposal["structured"], "unverified": []})
        architect_form = RecommendationForm(initial={
            **stage_initial, "run_id": proposal["run"].pk, "report_hash": proposal["hash"],
        })
    architect_checks = checks_for_display(proposal["checks"]) if proposal else []
    return {
        "architect_proposal": architect_proposal,
        "architect_proposal_source": proposal["plan"] if proposal else "",
        "architect_checks": architect_checks,
        "architect_unresolved": any(not check["resolved"] for check in architect_checks),
        "architect_form": architect_form,
        "architect_refinement_form": architect_refinement_form if architect_refinement_form is not None else (
            ArchitectRefinementForm(initial=architect_form.initial) if architect_form else None
        ),
        "investigations_active": any(
            investigation["status"] in AgentRun.ACTIVE
            for check in architect_checks for investigation in check["investigations"]
        ),
    }


def _current_gate_report(task, current_run):
    if not (
            current_run and current_run.status == AgentRun.Status.COMPLETED
            and current_run.stage == task.stage and task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW)
            and current_run.task_version == task.version and current_run.work_cycle == task.work_cycle
    ):
        return None
    report = final_agent_report(list(current_run.events.all()))
    report["run"] = current_run
    report["hash"] = hashlib.sha256(report["text"].encode("utf-8")).hexdigest()
    return report


def _review_summary(task, runs, current_report):
    """Return the run and work summary to show for the Review stage or a finished task."""
    if task.stage == Task.Stage.REVIEW and current_report:
        return current_report["run"], current_report["work_summary"]
    if task.stage == Task.Stage.FINISHED:
        review_run = runs.filter(
            stage=Task.Stage.REVIEW, task_version=task.version, work_cycle=task.work_cycle,
        ).first()
        if review_run and review_run.status == AgentRun.Status.COMPLETED:
            return review_run, final_agent_report(list(review_run.events.all()))["work_summary"]
    return None, None


def _requested_workflow_action(request, task, gate_form, rework_form, architect_refinement_form):
    workflow_action = request.GET.get("next_action", "")
    if gate_form is not None and gate_form.is_bound:
        workflow_action = gate_form.data.get("gate_action") or (
            "waiver" if gate_form.data.get("action") == "advance" and gate_form.data.get("result") != "passed"
            else "pass" if gate_form.data.get("result") == "passed" else "fail"
        )
    elif rework_form is not None and rework_form.is_bound:
        workflow_action = "refuse" if task.stage == Task.Stage.DEVELOPER else "rework"
    elif architect_refinement_form is not None and architect_refinement_form.is_bound:
        workflow_action = "refine_plan"
    if workflow_action not in ("pass", "fail", "hold", "waiver", "rework", "run", "approve", "refuse", "accept_plan", "refine_plan", "abandon_plan"):
        return ""
    return workflow_action


def _gate_initial_values(stage_initial, latest_decision, current_report, workflow_action):
    """Return initial values for the gate and rework forms."""
    gate_initial = dict(stage_initial)
    rework_initial = dict(stage_initial)
    current_run = current_report["run"] if current_report else None
    if latest_decision and not latest_decision.advanced:
        gate_initial.update(result=latest_decision.result, evidence=latest_decision.evidence, waiver=latest_decision.waiver)
    elif current_report and current_report["text"]:
        recommendation = current_report["recommendation"]
        if recommendation:
            gate_initial["evidence"] = recommendation_evidence(current_run, recommendation)
        else:
            gate_initial["evidence"] = f"Agent report from run #{current_run.pk} (not independently verified):\n{current_report['text']}"
    if current_report and current_report["recommendation"] and current_report["recommendation"]["recommendation"] == "rework":
        rework_initial["reason"] = recommendation_evidence(current_run, current_report["recommendation"])
    if workflow_action in ("pass", "fail", "hold", "waiver"):
        gate_initial.update(gate_action=workflow_action, action="save" if workflow_action in ("fail", "hold") else "advance")
        if workflow_action != "waiver":
            gate_initial.update(result={"pass": "passed", "fail": "failed", "hold": "unverified"}[workflow_action], waiver="")
        elif gate_initial.get("result") not in ("failed", "unverified"):
            gate_initial["result"] = "unverified"
    return gate_initial, rework_initial


def task_detail(request, task_id, gate_form=None, rework_form=None, architect_refinement_form=None, question_form=None, question_form_question_id=None,
                conversation_form=None, settings_forms=None, plan_draft_form=None, plan_draft_revision=None):
    from .breakdown import current_breakdown
    from .conversations import conversation_context, task_conversation
    from .settings import task_settings_context
    from .editing import TaskPlanDraftForm
    from ..attachments import request_attachment
    from ..dependencies import execution_block_reason

    if request.method == "POST" and request.POST.get("conversation_submit") == "1" and conversation_form is None:
        return task_conversation(request, task_id)
    task = get_object_or_404(Task.objects.select_related("parent"), pk=task_id)
    runs = task.runs.select_related("acp_endpoint")
    selected_run = request.GET.get("run") if request.method == "GET" else None
    if selected_run is not None:
        try:
            run = get_object_or_404(runs, pk=int(selected_run))
        except ValueError:
            raise Http404
        return redirect("run_activity", task_id=task.pk, run_id=run.pk)
    children = list(task.children.select_related("parent").prefetch_related(child_runs_prefetch()).order_by("pk"))
    mark_executing(children)
    for child in children:
        child.dependency_reason = execution_block_reason(child) if child.status == Task.Status.READY else ""
    current_run = runs.first()
    no_work_report = None
    if (
            task.finished and current_run and current_run.stage == Task.Stage.ARCHITECT
            and current_run.status == AgentRun.Status.COMPLETED and current_run.automation_processed_at
            and current_run.task_version == task.version and current_run.work_cycle == task.work_cycle
    ):
        no_work_report = parse_no_work(final_agent_report(list(current_run.events.all()))["text"])[0]
    pending_acp_reason, pending_acp_holders = "", []
    if current_run and current_run.status == AgentRun.Status.PENDING:
        pending_acp_reason, pending_acp_holders = pending_capacity(current_run)
    stage_initial = {"version": task.version, "stage_version": task.stage_version}
    developer_ready = bool(
        task.stage == Task.Stage.DEVELOPER and task.approval_state == Task.ApprovalState.PLAN_APPROVED
        and current_run and current_run.stage == Task.Stage.DEVELOPER
        and current_run.status == AgentRun.Status.COMPLETED
        and current_run.task_version == task.version and current_run.work_cycle == task.work_cycle
    )
    developer_report = final_agent_report(list(current_run.events.all()))["text"] if developer_ready else ""
    architect = _architect_context(task, stage_initial, architect_refinement_form)
    investigations_active = architect.pop("investigations_active")
    current_report = _current_gate_report(task, current_run)
    review_summary_run, review_summary = _review_summary(task, runs, current_report)
    latest_decision = task.gate_decisions.filter(
        stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
    ).first()
    epic_gate_is_ready = True
    epic_gate_results = []
    if task.kind == Task.Kind.EPIC and task.stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
        from ..dependencies import epic_gate_ready

        epic_gate_is_ready = epic_gate_ready(task)
        epic_gate_results = list(task.gate_decisions.filter(
            stage=task.stage, task_version=task.version, work_cycle=task.work_cycle, advanced=False,
        ).values_list("result", flat=True))
    workflow_action = _requested_workflow_action(request, task, gate_form, rework_form, architect_refinement_form)
    gate_initial, rework_initial = _gate_initial_values(stage_initial, latest_decision, current_report, workflow_action)
    indexing_active = Task.objects.filter(
        relates_indexing__in=[Task.IndexingStatus.PENDING, Task.IndexingStatus.IN_PROGRESS],
    ).exists()
    current_run_active = bool(current_run and current_run.status in AgentRun.ACTIVE)
    progress_tasks = children if task.kind == Task.Kind.EPIC and task.stage == Task.Stage.IMPLEMENTATION else []
    if (task.stage == Task.Stage.DEVELOPER and current_run_active and current_run.stage == Task.Stage.DEVELOPER
            and current_run.task_version == task.version and current_run.work_cycle == task.work_cycle):
        progress_tasks = [task]
    progress = developer_progress(progress_tasks)
    epic_swimlanes = _epic_swimlanes(children, progress) if task.kind == Task.Kind.EPIC else None
    children_active = any(item["run_status"] for lane in epic_swimlanes or () for item in lane["children"])
    show_next_action_request = (
            not current_run_active
            and not (current_run and current_run.status == AgentRun.Status.INTERRUPTED)
            and not task.finished
            and task.status == Task.Status.READY
            and (
                    task.stage == Task.Stage.DRAFT
                    or (task.stage == Task.Stage.ARCHITECT and task.approval_state == Task.ApprovalState.DRAFT)
            )
    )
    can_approve_request = (
            task.stage in (Task.Stage.DRAFT, Task.Stage.ARCHITECT)
            and task.approval_state == Task.ApprovalState.DRAFT
            and task.status == Task.Status.READY
            and not task.finished
            and not task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
    )
    return render(request, "tasks/detail.html", {
        "task": task,
        "request_attachment": request_attachment(task),
        "plan_draft_form": plan_draft_form if plan_draft_form is not None else TaskPlanDraftForm(
            initial={"plan": task.plan}, auto_id="draft_%s",
        ),
        "plan_draft_revision": plan_draft_revision if plan_draft_revision is not None else StageForm(
            initial=stage_initial, auto_id="plan_revision_%s",
        ),
        **task_settings_context(task, **(settings_forms or {})),
        **conversation_context(task, request.GET.get("conversation_page"), conversation_form),
        "breakdown": current_breakdown(task) if task.stage == Task.Stage.BREAKDOWN else None,
        "children": children,
        "epic_swimlanes": epic_swimlanes,
        "children_done": sum(child.status == Task.Status.DONE for child in children),
        "children_abandoned": sum(child.status == Task.Status.ABANDONED for child in children),
        "inline_title_edit": True,
        "can_approve_request": can_approve_request,
        "show_next_action_request": show_next_action_request,
        "workflow_action": workflow_action,
        "workflow_continue_block_reason": workflow_continue_block_reason(task, current_run),
        "manual_workflow_actions_available": not workflow_action_blocked(task),
        "epic_gate_is_ready": epic_gate_is_ready,
        "epic_gate_has_recorded_result": bool(epic_gate_results),
        "epic_gate_has_failed": "failed" in epic_gate_results,
        **task_link_context(task),
        "workflow_steps": _workflow_steps(task),
        "stage_form": StageForm(initial=stage_initial),
        "gate_form": gate_form if gate_form is not None else GateDecisionForm(initial=gate_initial),
        "rework_form": rework_form if rework_form is not None else ReworkForm(initial=rework_initial),
        "recommendation_form": RecommendationForm(initial={
            **stage_initial, "run_id": current_run.pk, "report_hash": current_report["hash"],
        }) if current_report else None,
        "current_report": current_report,
        "no_work_report": no_work_report,
        "pending_acp_reason": pending_acp_reason,
        "pending_acp_holders": pending_acp_holders,
        "review_summary": review_summary,
        "review_summary_run": review_summary_run,
        "latest_decision": latest_decision,
        "developer_report": developer_report,
        "developer_progress": progress.get(task.pk),
        **architect,
        "approvals": task.approvals.all(),
        "external_work_records": task.external_work_records.all()[:50],
        "gate_decisions": task.gate_decisions.all(),
        "run": current_run,
        "deferred_origin": getattr(task, "deferred_origin", None),
        "current_run": current_run,
        "current_run_active": current_run_active,
        "should_poll": current_run_active or children_active or indexing_active or investigations_active,
        "indexing_active": indexing_active,
        "suggestions": suggestion_rows(task),
        "developer_ready": developer_ready,
        "runs": runs,
        **run_attention_context(current_run, question_form, question_form_question_id),
        **task_acp_state(task),
    }, status=400 if conversation_form is not None and conversation_form.errors else 200)
