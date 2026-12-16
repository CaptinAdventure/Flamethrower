import json
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .activity import format_activity
from .detail import run_attention_context
from .usage import format_cost_amount
from ..acp import AcpUnavailable, create_project_run, pending_capacity
from ..agent_scheduler import wake_scheduler
from ..models import AcpEndpoint, AgentLinkProposal, AgentRun, LinkType, RunEvent, Task, TaskLink
from ..recommendations import chat_answer, final_agent_report, project_answer


class ProjectQuestionForm(forms.Form):
    question = forms.CharField(max_length=200000, widget=forms.Textarea(attrs={"rows": 8}))
    mode = forms.ChoiceField(
        choices=[(AgentRun.ProjectMode.INQUIRY, AgentRun.ProjectMode.INQUIRY.label),
                 (AgentRun.ProjectMode.PLANNING, AgentRun.ProjectMode.PLANNING.label)],
        initial=AgentRun.ProjectMode.INQUIRY, required=False,
        label="Project action",
        help_text="Create and organize work immediately creates, approves, and links new work and may start runs. "
                  "Edits to existing work can invalidate approvals; changes remain if interrupted.",
    )
    endpoint = forms.ModelChoiceField(
        queryset=AcpEndpoint.objects.none(), required=False, empty_label="Automatic",
        label="ACP endpoint",
    )
    brave_mode = forms.BooleanField(
        required=False, label="Enable Brave Mode for this run",
        help_text="Automatically allow permission requests, including commands, file access, and network operations.",
    )
    confirm_brave_mode = forms.BooleanField(
        required=False, label="I understand Brave Mode bypasses permission prompts for this run",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["endpoint"].queryset = AcpEndpoint.objects.filter(enabled=True)

    def clean(self):
        values = super().clean()
        if values.get("brave_mode") and not values.get("confirm_brave_mode"):
            self.add_error("confirm_brave_mode", "Confirm before enabling Brave Mode.")
        return values


@require_http_methods(["GET", "POST"])
def project_runs(request):
    form = ProjectQuestionForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            run = create_project_run(
                form.cleaned_data["question"], form.cleaned_data["endpoint"],
                mode=form.cleaned_data["mode"] or AgentRun.ProjectMode.INQUIRY,
                brave_mode=form.cleaned_data["brave_mode"],
            )
        except AcpUnavailable as error:
            form.add_error(None, str(error))
        else:
            wake_scheduler()
            return redirect("project_run_detail", run_id=run.pk)
    return render(request, "tasks/project_runs.html", {
        "form": form,
        "runs": AgentRun.objects.filter(stage=AgentRun.PROJECT, task__isnull=True).select_related("acp_endpoint"),
    }, status=400 if request.method == "POST" else 200)


def project_run_detail(request, run_id, *, question_form=None, question_form_question_id=None, status=200):
    run = get_object_or_404(
        AgentRun.objects.select_related("acp_endpoint", "usage_snapshot"),
        pk=run_id, stage=AgentRun.PROJECT, task__isnull=True,
    )
    usage = getattr(run, "usage_snapshot", None)
    events = list(run.events.all())
    changes = []
    for event in events:
        if event.kind == "project task change":
            change = json.loads(event.content)
            result = change["result"]
            if change["operation"] in ("create_task", "update_task", "update_metadata", "approve_request", "approve_plan"):
                actions = {
                    "create_task": "Created", "update_task": "Edited", "update_metadata": "Updated details",
                    "approve_request": "Request approved", "approve_plan": "Plan approved",
                }
                changes.append({
                    "action": actions[change["operation"]],
                    "task_id": result["id"], "title": result["title"],
                    "fields": ", ".join(
                        key for key in (
                            ("title", "request", "plan") if change["operation"] == "update_task"
                            else ("status", "severity", "blocked_reason")
                        ) if key in change["input"]
                    ) if change["operation"] in ("update_task", "update_metadata") else "",
                })
            elif change["operation"] == "link_task":
                changes.append({
                    "action": "Linked", "task_id": result["source_id"], "target_id": result["target_id"],
                    "relationship": change.get("relationship", "related to"),
                })
    answer = ""
    if run.status == AgentRun.Status.COMPLETED:
        last_message = next((index for index in range(len(events) - 1, -1, -1) if events[index].kind == "message"), None)
        if last_message is not None:
            text = final_agent_report(events[:last_message + 1])["text"]
            is_chat = run.project_mode == AgentRun.ProjectMode.CHAT
            answer = chat_answer(text) if is_chat else project_answer(text)
            if answer:
                lines = text.splitlines()
                marker = "FLAMETHROWER_CHAT_ANSWER" if is_chat else "FLAMETHROWER_PROJECT_ANSWER"
                prefix = "\n".join(lines[:lines.index(marker)]).strip()
                if prefix:
                    answer = f"{prefix}\n\n{answer}"
    pending_reason, pending_holders = pending_capacity(run) if run.status == AgentRun.Status.PENDING else ("", [])
    return render(request, "tasks/project_run_detail.html", {
        "run": run, "current_run": run,
        "usage": usage, "usage_cost": format_cost_amount(usage.cost_amount) if usage else None,
        "events": format_activity(events),
        "changes": changes,
        "answer": answer,
        "pending_acp_reason": pending_reason,
        "pending_acp_holders": pending_holders,
        "investigation": getattr(run, "architect_investigation", None),
        "proposals": run.link_proposals.select_related("source", "target", "link_type"),
        "should_poll": run.status in AgentRun.ACTIVE,
        **run_attention_context(run, question_form, question_form_question_id),
    }, status=status)


@require_POST
def decide_project_link(request, proposal_id):
    decision = request.POST.get("decision")
    if decision not in ("accept", "reject"):
        return render(request, "tasks/error.html", {"message": "Invalid proposal decision."}, status=400)
    with transaction.atomic():
        AgentLinkProposal.objects.filter(pk=proposal_id).update(outcome=F("outcome"))
        proposal = get_object_or_404(
            AgentLinkProposal.objects.select_for_update().select_related("run", "source", "target", "link_type"),
            pk=proposal_id, run__task__isnull=True, run__stage=AgentRun.PROJECT,
        )
        if proposal.outcome != AgentLinkProposal.Outcome.PENDING:
            return render(request, "tasks/error.html", {"message": "This proposal has already been decided."}, status=409)
        if decision == "accept":
            tasks = {item.pk: item for item in Task.objects.select_for_update().filter(
                pk__in=[proposal.source_id, proposal.target_id],
            )}
            link_type = LinkType.objects.select_for_update().get(pk=proposal.link_type_id)
            if (
                    tasks[proposal.source_id].version != proposal.source_version
                    or tasks[proposal.target_id].version != proposal.target_version
                    or link_type.outward_description != proposal.outward_description
                    or link_type.inward_description != proposal.inward_description
            ):
                return render(request, "tasks/error.html", {
                    "message": "The tasks or relationship changed since this proposal. Review and request a new proposal.",
                }, status=409)
            try:
                link, created = TaskLink.objects.get_or_create(
                    source=proposal.source, target=proposal.target, link_type=proposal.link_type,
                )
            except ValidationError as error:
                return render(request, "tasks/error.html", {"message": "; ".join(error.messages)}, status=409)
            proposal.outcome = AgentLinkProposal.Outcome.ACCEPTED
            result = "created" if created else "already exists"
        else:
            proposal.outcome = AgentLinkProposal.Outcome.REJECTED
            result = "rejected"
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=["outcome", "decided_at"])
        RunEvent.objects.create(run=proposal.run, kind="human link decision", content=json.dumps({
            "proposalId": proposal.pk, "sourceTaskId": proposal.source_id,
            "destinationTaskId": proposal.target_id, "linkType": proposal.outward_description,
            "result": result,
        }, ensure_ascii=False))
    return redirect("project_run_detail", run_id=proposal.run_id)
