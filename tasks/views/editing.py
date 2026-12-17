import logging
from django import forms
from django.contrib import messages
from django.db import connection, transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import Truncator
from django.views.decorators.http import require_http_methods, require_POST

from .board import task_list
from ..attachments import request_attachment, request_attachment_will_change, set_request_attachment
from ..breakdown import EPIC_CHILD_REVISION_PAUSE
from ..forms import QuickTaskForm, StageForm, TaskForm, TaskMetadataForm
from ..forms.task import ImageUploadField
from ..models import AgentRun, Approval, RunEvent, Task
from ..title_generation import UnusableTitleError, generate_title

logger = logging.getLogger(__name__)


class TaskTitleForm(forms.Form):
    title = forms.CharField(max_length=200)


class TaskRequestForm(forms.Form):
    request = forms.CharField(widget=forms.Textarea)
    request_image = ImageUploadField(label="Request screenshot")
    remove_request_image = forms.BooleanField(label="Remove request screenshot", required=False)


class TaskPlanForm(forms.Form):
    plan = forms.CharField(widget=forms.Textarea(attrs={"rows": 18}))


class TaskPlanDraftForm(forms.Form):
    plan = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 12}))


def _content_edit_block_reason(task, field, *, lock_parent=False):
    if task.finished or task.status != Task.Status.READY:
        return "Reopen or restore this task to Ready before revising and restarting its workflow."
    if task.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
        return "Finish or cancel active runs and acknowledge interruptions before revising this task."
    if task.kind == Task.Kind.EPIC and task.children.filter(
            runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED),
    ).exists():
        return "Finish or cancel child runs and acknowledge interruptions before revising this Epic."
    if task.parent_id:
        parent = Task.objects.select_for_update().get(pk=task.parent_id) if lock_parent else task.parent
        if parent.kind == Task.Kind.EPIC and parent.stage != Task.Stage.IMPLEMENTATION:
            return "Reconcile the Epic before revising and restarting a child task."
    if field == "plan" and task.approval_state == Task.ApprovalState.DRAFT:
        return "Approve the request before approving an edited plan, or send the revised request to the Architect."
    return ""


@require_http_methods(["GET", "POST"])
def edit_task_content(request, task_id, *, field):
    from ..automation import continue_automatic_task

    task = get_object_or_404(Task, pk=task_id)
    form_class = TaskRequestForm if field == "request" else TaskPlanForm
    form = form_class(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        initial={field: getattr(task, field)},
    )
    revision = StageForm(request.POST if request.method == "POST" else None, initial={
        "version": task.version, "stage_version": task.stage_version,
    })
    block_reason = _content_edit_block_reason(task, field, lock_parent=True)
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid() and revision.is_valid():
            with transaction.atomic():
                task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
                if connection.vendor == "sqlite":
                    Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
                block_reason = _content_edit_block_reason(task, field)
                if task.is_stale(**revision.cleaned_data):
                    form.add_error(None, "This task changed. Reload before revising it.")
                    status = 409
                elif block_reason:
                    form.add_error(None, block_reason)
                    status = 409
                else:
                    values = {key: getattr(task, key) for key in ("title", "request", "plan")}
                    values[field] = form.cleaned_data[field]
                    if field == "request":
                        values["plan"] = ""
                    request_image = form.cleaned_data.get("request_image")
                    remove_request_image = form.cleaned_data.get("remove_request_image", False)
                    if not persist_task_content(
                            task.pk, task, values, **revision.cleaned_data,
                            request_image=request_image, remove_request_image=remove_request_image,
                    ):
                        form.add_error(None, "The task or its Epic changed. Resolve related runs and reload before revising.")
                        status = 409
                    else:
                        next_stage = (
                            Task.Stage.ARCHITECT if field == "request" else
                            Task.Stage.BREAKDOWN if task.kind == Task.Kind.EPIC else Task.Stage.DEVELOPER
                        )
                        Task.objects.filter(pk=task.pk).update(
                            approval_state=Task.ApprovalState.SCOPE_APPROVED if field == "request" else Task.ApprovalState.PLAN_APPROVED,
                            stage=next_stage, version=task.version + 1, stage_version=task.stage_version + 1,
                            work_cycle=task.work_cycle + 1, automatic_pause_reason="", automatic_gate_returns={},
                            rework_note="", updated_at=timezone.now(),
                        )
                        if task.kind == Task.Kind.EPIC:
                            task.children.exclude(status__in=(Task.Status.DONE, Task.Status.ABANDONED)).update(
                                automatic_pause_reason=EPIC_CHILD_REVISION_PAUSE,
                            )
                        previous_plan = f"\n\nPrevious plan (superseded):\n{task.plan}" if field == "request" and task.plan else ""
                        Approval.objects.create(
                            task=task, kind=Approval.Kind.SCOPE if field == "request" else Approval.Kind.PLAN,
                            content=(
                                        "Human approved the revised request and sent it back to the Architect."
                                        if field == "request" else "Human approved the edited plan and resumed the workflow."
                                    ) + f"\n\nRequest: {task.title}\n\n{values['request']}\n\nPlan:\n{values['plan']}" + previous_plan,
                        )
                        transaction.on_commit(lambda: continue_automatic_task(task_id))
                        return redirect("task_detail", task_id=task_id)
        elif not revision.is_valid():
            form.add_error(None, "Invalid task revision. Reload before revising.")
    return render(request, "tasks/content_edit.html", {
        "task": task, "form": form, "version_form": revision, "field": field, "block_reason": block_reason,
        "request_attachment": request_attachment(task),
    }, status=status)


@transaction.atomic
def persist_task_content(
        task_id, original, values, version, stage_version, *,
        acp_selection=None, selected_acp_endpoint=None, update_acp=False,
        request_image=None, remove_request_image=False,
):
    attachment_changed = request_attachment_will_change(
        original, request_image, remove=remove_request_image,
    )
    content_changed = any(
        values[key] != getattr(original, key) for key in ("title", "request", "plan")
    ) or attachment_changed
    from ..dependencies import has_running_dependents

    if content_changed and original.parent_id:
        parent = Task.objects.select_for_update().get(pk=original.parent_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=parent.pk).update(stage_version=F("stage_version"))
        planning_draft = (
                parent.stage == Task.Stage.DRAFT and original.stage == Task.Stage.DRAFT
                and original.approval_state == Task.ApprovalState.DRAFT
        )
        if parent.kind == Task.Kind.EPIC and parent.stage != Task.Stage.IMPLEMENTATION and not planning_draft:
            return False
    if content_changed and original.status in (Task.Status.DONE, Task.Status.ABANDONED) and has_running_dependents(original):
        return False
    if content_changed and original.kind == Task.Kind.EPIC and original.children.exists():
        Task.objects.select_for_update().get(pk=task_id)
        if connection.vendor == "sqlite":
            Task.objects.filter(pk=task_id).update(stage_version=F("stage_version"))
        if original.children.filter(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
            return False
    acp_changed = update_acp and (
            acp_selection != original.acp_selection
            or selected_acp_endpoint != original.selected_acp_endpoint
    )
    candidates = Task.objects.filter(pk=task_id, version=version, stage_version=stage_version)
    if not content_changed:
        if not acp_changed:
            return True
        return bool(candidates.exclude(runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).update(
            selected_acp_endpoint=selected_acp_endpoint,
            stage_version=F("stage_version") + 1,
            updated_at=timezone.now(),
        ))

    approval_state = original.approval_state
    if attachment_changed or values["title"] != original.title or values["request"] != original.request:
        approval_state = Task.ApprovalState.DRAFT
        stage = Task.Stage.DRAFT
    elif values["plan"] != original.plan and approval_state == Task.ApprovalState.PLAN_APPROVED:
        approval_state = Task.ApprovalState.SCOPE_APPROVED
        stage = Task.Stage.ARCHITECT
    else:
        stage = original.stage
    request_changed = (
            values["title"] != original.title or values["request"] != original.request or attachment_changed
    )
    plan_changed = values["plan"] != original.plan
    pause_reason = original.automatic_pause_reason
    gate_returns = original.automatic_gate_returns
    if (
            (request_changed and original.approval_state in (Task.ApprovalState.SCOPE_APPROVED, Task.ApprovalState.PLAN_APPROVED))
            or (plan_changed and original.approval_state == Task.ApprovalState.PLAN_APPROVED)
    ):
        pause_reason = "An approved request or plan changed. Review and reapprove it before continuing the workflow."
        gate_returns = {}
    indexing_updates = {}
    if values["title"] != original.title or values["request"] != original.request:
        indexing_updates = {
            "relates_indexing": Task.IndexingStatus.PENDING,
            "indexing_revision": F("indexing_revision") + 1,
            "indexing_error": "", "embedding": None,
        }
    acp_update = {} if not update_acp else {
        "selected_acp_endpoint": selected_acp_endpoint,
    }
    changed = candidates.exclude(runs__status__in=AgentRun.ACTIVE).update(
        title=values["title"], request=values["request"], plan=values["plan"],
        approval_state=approval_state, stage=stage, rework_note="", stage_version=F("stage_version") + 1,
        automatic_pause_reason=pause_reason, automatic_gate_returns=gate_returns,
        version=F("version") + 1, updated_at=timezone.now(),
        status=Task.Status.READY if original.status == Task.Status.DONE else original.status,
        **indexing_updates,
        **acp_update,
    )
    if changed and attachment_changed:
        set_request_attachment(original, request_image, remove=remove_request_image)
    if changed and original.kind == Task.Kind.EPIC and original.children.exists():
        original.children.exclude(status__in=(Task.Status.DONE, Task.Status.ABANDONED)).update(
            automatic_pause_reason=EPIC_CHILD_REVISION_PAUSE,
        )
    return bool(changed)


@require_POST
def quick_task(request):
    quick_form = QuickTaskForm(request.POST)
    if not quick_form.is_valid():
        return task_list(request, quick_form=quick_form, status=400)
    action = request.POST.get("action", "create")
    if action not in ("create", "edit"):
        return render(request, "tasks/error.html", {"message": "Invalid quick task action."}, status=400)
    request_text = quick_form.cleaned_data["request"]
    title_notice = ""
    try:
        title = generate_title(request_text)
    except UnusableTitleError:
        logger.warning("The local model produced an unusable quick task title")
        title = Truncator(" ".join(request_text.split())).chars(200)
        title_notice = "The local model produced an unusable title, so the request text was used instead. Review the title."
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        logger.exception("Could not generate a quick task title")
        form = TaskForm(initial={"request": request_text})
        return render(request, "tasks/form.html", {
            "form": form, "creating": True,
            "title_generation_error": f"Could not generate a title locally ({type(error).__name__}). Enter one manually.",
        })
    values = {"kind": Task.Kind.EPIC, "title": title, "request": request_text, "plan": ""}
    if action == "edit":
        form = TaskForm(initial=values)
    else:
        form = TaskForm(values)
        if form.is_valid():
            form.save()
            if title_notice:
                messages.warning(request, title_notice)
            return redirect("task_list")
    return render(request, "tasks/form.html", {
        "form": form, "creating": True, "generated_title": not title_notice, "title_notice": title_notice,
    })


@require_http_methods(["GET", "POST"])
def task_create(request):
    form = TaskForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            task = form.save()
            set_request_attachment(task, form.cleaned_data.get("request_image"))
        return redirect("task_detail", task_id=task.pk)
    return render(request, "tasks/form.html", {"form": form, "creating": True})


@require_POST
def set_task_metadata(request, task_id):
    from .api_support import action_error

    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        form = TaskMetadataForm(request.POST, task=task)
        version_form = StageForm(request.POST)
        if not version_form.is_valid():
            return action_error(request, "Invalid task details request. Reload and try again.", 400)
        if task.is_stale(version_form.cleaned_data["version"], version_form.cleaned_data["stage_version"]):
            return action_error(request, "The task changed. Reload before changing its details.", 409)
        if not form.is_valid():
            if getattr(request, "_mcp_action", False):
                return action_error(request, "Task changes are invalid or stale.", 400, errors=form.errors)
            from .detail import task_detail

            response = task_detail(request, task_id, settings_forms={"metadata_form": form})
            response.status_code = 400
            return response
        status = form.cleaned_data["status"]
        if status != task.status and task.parent_id:
            parent = Task.objects.select_for_update().get(pk=task.parent_id)
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=parent.pk).update(stage_version=F("stage_version"))
            if parent.kind == Task.Kind.EPIC and parent.stage != Task.Stage.IMPLEMENTATION:
                return action_error(request, "Reconcile the epic before changing a child task.", 409)
        from ..dependencies import has_running_dependents

        if task.status == Task.Status.ABANDONED and status != Task.Status.ABANDONED and has_running_dependents(task):
            return action_error(request, "A dependent task is running. Stop it before reopening this prerequisite.", 409)
        managed_run = getattr(request, "_managed_run", None)
        blocking_run = None
        if status != task.status and status == Task.Status.BLOCKED and managed_run:
            blocking_run = task.runs.select_for_update().filter(
                pk=managed_run.pk, status__in=AgentRun.EXECUTING, cancel_requested=False,
            ).first()
        active_runs = task.runs.filter(status__in=AgentRun.ACTIVE)
        if blocking_run:
            active_runs = active_runs.exclude(pk=blocking_run.pk)
        if status != task.status and status in (Task.Status.BLOCKED, Task.Status.ABANDONED) and active_runs.exists():
            return action_error(request, "Finish or cancel the active run before blocking or abandoning this task.", 409)
        if status != task.status and status in (Task.Status.BLOCKED, Task.Status.ABANDONED) and task.kind == Task.Kind.EPIC and task.children.filter(
                runs__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED),
        ).exists():
            return action_error(request, "Finish or acknowledge child runs before blocking or abandoning this epic.", 409)
        reason = form.cleaned_data["blocked_reason"] if status == Task.Status.BLOCKED else ""
        if (status, form.cleaned_data["severity"], reason) == (task.status, task.severity, task.blocked_reason):
            return _metadata_redirect(request, task_id)
        pause_reason = task.automatic_pause_reason
        if status != Task.Status.READY and not pause_reason:
            pause_reason = "Task status prevents advancement. Set it to Ready before continuing the workflow."
        candidates = Task.objects.filter(pk=task.pk, version=task.version, stage_version=task.stage_version)
        if status != task.status and status in (Task.Status.BLOCKED, Task.Status.ABANDONED) and not blocking_run:
            candidates = candidates.exclude(runs__status__in=AgentRun.ACTIVE)
        changed = candidates.update(
            status=status, severity=form.cleaned_data["severity"], blocked_reason=reason,
            automatic_pause_reason=pause_reason, stage_version=F("stage_version") + 1, updated_at=timezone.now(),
        )
        if not changed:
            return action_error(request, "The task changed. Reload before changing its details.", 409)
        if blocking_run:
            blocking_run.cancel_requested = True
            blocking_run.save(update_fields=["cancel_requested"])
            RunEvent.objects.create(
                run=blocking_run, kind="status", content="Cancellation requested because the agent blocked this task.",
            )
        if status != task.status and status == Task.Status.ABANDONED:
            from ..dependencies import wake_dependents

            transaction.on_commit(lambda: wake_dependents(task_id))
    return _metadata_redirect(request, task_id)


def _metadata_redirect(request, task_id):
    from django.urls import reverse

    url = reverse("task_detail", args=[task_id])
    return redirect(url + "#settings" if request.POST.get("return_to") == "settings" else url)


@require_http_methods(["GET", "POST"])
def task_edit(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    if request.method == "GET":
        return redirect("task_detail", task_id=task_id)
    run_active = task.runs.filter(status__in=AgentRun.ACTIVE).exists()
    if run_active:
        from .api_support import action_error

        return action_error(request, "Cannot edit a task while its agent is running.", 409)
    files = None if getattr(request, "_mcp_action", False) else request.FILES or None
    form = TaskForm(request.POST or None, files, instance=task)
    version_form = StageForm(request.POST or None, initial={"version": task.version, "stage_version": task.stage_version})
    if request.method == "POST" and form.is_valid() and version_form.is_valid():
        # ModelForm validation mutates its instance; fetch the persisted values separately.
        original = get_object_or_404(Task, pk=task_id)
        values = form.cleaned_data
        if original.is_stale(version_form.cleaned_data["version"], version_form.cleaned_data["stage_version"]):
            form.add_error(None, "This task changed in another view. Reload before editing.")
            from .api_support import action_error

            return action_error(request, "This task changed in another view. Reload before editing.", 409, errors=form.errors)
        acp_selection = values["acp_selection"]
        selected_acp_endpoint = values["selected_acp_endpoint"]
        request_image = values.get("request_image")
        remove_request_image = values.get("remove_request_image", False)
        if persist_task_content(
                task_id, original, values,
                version_form.cleaned_data["version"], version_form.cleaned_data["stage_version"],
                acp_selection=acp_selection, selected_acp_endpoint=selected_acp_endpoint,
                update_acp=not getattr(request, "_mcp_action", False),
                request_image=request_image, remove_request_image=remove_request_image,
        ):
            return redirect("task_detail", task_id=task_id)
        form.add_error(None, "This task changed in another view. Reload before editing.")
    from .api_support import action_error

    errors = form.errors or version_form.errors
    status = 409 if form.non_field_errors() else 400
    message = "Task changes are invalid or stale."
    if not getattr(request, "_mcp_action", False) and errors:
        message += " " + errors.as_text()
    return action_error(request, message, status, errors=errors)


@require_POST
def update_task_plan(request, task_id):
    from django.urls import reverse
    from .detail import task_detail

    form = TaskPlanDraftForm(request.POST, auto_id="draft_%s")
    revision = StageForm(request.POST, auto_id="plan_revision_%s")
    form_valid = form.is_valid()
    revision_valid = revision.is_valid()
    status = 400
    if form_valid and revision_valid:
        with transaction.atomic():
            task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=task.pk).update(stage_version=F("stage_version"))
            if task.is_stale(**revision.cleaned_data):
                form.add_error(None, "This task changed. Reload before editing the plan.")
                status = 409
            elif task.runs.filter(status__in=AgentRun.ACTIVE).exists():
                form.add_error(None, "Cannot edit a task while its agent is running.")
                status = 409
            else:
                values = {"title": task.title, "request": task.request, "plan": form.cleaned_data["plan"]}
                if persist_task_content(task_id, task, values, **revision.cleaned_data):
                    return redirect(reverse("task_detail", args=[task_id]) + "#plan")
                form.add_error(None, "The task or its Epic changed. Resolve related runs and reload before editing.")
                status = 409
    elif not revision_valid:
        form.add_error(None, "Invalid task revision. Reload before editing the plan.")
    response = task_detail(request, task_id, plan_draft_form=form, plan_draft_revision=revision)
    response.status_code = status
    return response


@require_POST
def update_task_title(request, task_id):
    title_form = TaskTitleForm(request.POST)
    version_form = StageForm(request.POST)
    if not title_form.is_valid() or not version_form.is_valid():
        errors = {}
        if title_form.errors:
            errors.update(title_form.errors.get_json_data())
        if version_form.errors:
            errors.update(version_form.errors.get_json_data())
        return JsonResponse({"errors": errors}, status=400)

    version = version_form.cleaned_data["version"]
    stage_version = version_form.cleaned_data["stage_version"]
    title = title_form.cleaned_data["title"]
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.parent_id:
            parent = Task.objects.select_for_update().get(pk=task.parent_id)
            if connection.vendor == "sqlite":
                Task.objects.filter(pk=parent.pk).update(stage_version=F("stage_version"))
            if parent.kind == Task.Kind.EPIC and parent.stage != Task.Stage.IMPLEMENTATION:
                return JsonResponse({"error": "Reconcile the epic before editing a child task."}, status=409)
        if task.runs.filter(status__in=AgentRun.ACTIVE).exists():
            return JsonResponse({"error": "Cannot edit a task while its agent is running."}, status=409)
        if task.is_stale(version, stage_version):
            return JsonResponse({"error": "This task changed in another view. Reload before editing."}, status=409)

        if title != task.title:
            if task.kind == Task.Kind.EPIC and task.children.exists():
                values = {"title": title, "request": task.request, "plan": task.plan}
                if not persist_task_content(task_id, task, values, version, stage_version):
                    return JsonResponse({"error": "Finish or acknowledge child runs before editing the epic."}, status=409)
                task.refresh_from_db()
                return JsonResponse({"title": task.title, "version": task.version, "stage_version": task.stage_version})
            changed = Task.objects.filter(
                pk=task_id, version=version, stage_version=stage_version,
            ).exclude(runs__status__in=AgentRun.ACTIVE).update(
                title=title,
                stage_version=F("stage_version") + 1,
                relates_indexing=Task.IndexingStatus.PENDING,
                indexing_revision=F("indexing_revision") + 1,
                indexing_error="",
                embedding=None,
                updated_at=timezone.now(),
            )
            if not changed:
                return JsonResponse({"error": "This task changed in another view. Reload before editing."}, status=409)
            task.refresh_from_db()

    return JsonResponse({
        "title": task.title,
        "version": task.version,
        "stage_version": task.stage_version,
    })


@require_POST
def update_task_request(request, task_id):
    request_form = TaskRequestForm(request.POST, request.FILES)
    version_form = StageForm(request.POST)
    if not request_form.is_valid() or not version_form.is_valid():
        errors = {}
        if request_form.errors:
            errors.update(request_form.errors.get_json_data())
        if version_form.errors:
            errors.update(version_form.errors.get_json_data())
        return JsonResponse({"errors": errors}, status=400)

    version = version_form.cleaned_data["version"]
    stage_version = version_form.cleaned_data["stage_version"]
    with transaction.atomic():
        task = get_object_or_404(Task.objects.select_for_update(), pk=task_id)
        if task.runs.filter(status__in=AgentRun.ACTIVE).exists():
            return JsonResponse({"error": "Cannot edit a task while its agent is running."}, status=409)
        if task.is_stale(version, stage_version):
            return JsonResponse({"error": "This task changed in another view. Reload before editing."}, status=409)
        values = {"title": task.title, "request": request_form.cleaned_data["request"], "plan": task.plan}
        request_image = request_form.cleaned_data.get("request_image")
        remove_request_image = request_form.cleaned_data.get("remove_request_image", False)
        if not persist_task_content(
                task_id, task, values, version, stage_version,
                request_image=request_image, remove_request_image=remove_request_image,
        ):
            return JsonResponse({"error": "This task changed in another view. Reload before editing."}, status=409)
        task.refresh_from_db()

    return JsonResponse({
        "request": task.request,
        "version": task.version,
        "stage_version": task.stage_version,
    })
