from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..external_work import ExternalWorkConflict, decide_external_work, propose_external_work, task_has_work_needing_attention
from ..forms.external_work import ExternalWorkEntryFormSet, ExternalWorkForm, external_payload
from ..models import ExternalWorkRecord, Task


@require_http_methods(["GET", "POST"])
def create_external_work(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    status = 200
    copied_review_record = None
    if request.method == "POST":
        form = ExternalWorkForm(request.POST)
        entries = ExternalWorkEntryFormSet(request.POST, prefix="events")
        form_valid, entries_valid = form.is_valid(), entries.is_valid()
        status = 400
        if form_valid and entries_valid:
            try:
                payload = external_payload(form, entries.cleaned_data)
                record = propose_external_work(
                    task.pk, form.cleaned_data["version"], form.cleaned_data["stage_version"],
                    payload, submitted_by="human",
                )
            except ExternalWorkConflict as error:
                status = 409
                form.add_error(None, str(error))
            except ValueError as error:
                form.add_error(None, str(error))
            else:
                return redirect("external_work_detail", task_id=task.pk, record_id=record.pk)
    else:
        initial = {"version": task.version, "stage_version": task.stage_version}
        event_initial = []
        copy_id = request.GET.get("copy")
        if copy_id:
            try:
                copy_id = int(copy_id)
            except ValueError:
                raise Http404
            original = get_object_or_404(ExternalWorkRecord, pk=copy_id, task=task)
            if "review" in original.payload:
                copied_review_record = original
            initial.update({f"testing_{key}": value for key, value in original.payload["testing"].items()})
            event_initial = original.payload["events"]
        form = ExternalWorkForm(initial=initial)
        entries = ExternalWorkEntryFormSet(initial=event_initial, prefix="events")
    return render(request, "tasks/external_work_form.html", {
        "task": task, "form": form, "entries": entries, "copied_review_record": copied_review_record,
    }, status=status)


@require_GET
def external_work_detail(request, task_id, record_id):
    task = get_object_or_404(Task, pk=task_id)
    record = get_object_or_404(ExternalWorkRecord, pk=record_id, task=task)
    stale = (
        task.version != record.task_version or task.stage_version != record.stage_version
        or task.work_cycle != record.work_cycle or task.stage != record.source_stage
        or task.state != record.source_state or task.status != record.source_status or task.finished
    )
    run_needs_attention = task_has_work_needing_attention(task)
    return render(request, "tasks/external_work_detail.html", {
        "task": task, "record": record, "stale": stale, "run_needs_attention": run_needs_attention,
        "status_needs_attention": task.status not in (Task.Status.READY, Task.Status.NON_ACCEPTED),
        "gates": [{"name": "Testing", "data": record.payload["testing"]}] + (
            [{"name": "Review (historical)", "data": record.payload["review"]}]
            if "review" in record.payload else []
        ),
    })


@require_POST
def decide_external_work_view(request, task_id, record_id):
    record = get_object_or_404(ExternalWorkRecord, pk=record_id, task_id=task_id)
    action = request.POST.get("action")
    if action not in ("accept", "reject"):
        return render(request, "tasks/error.html", {"message": "Invalid external-work decision."}, status=400)
    try:
        decide_external_work(record.pk, action)
    except ExternalWorkConflict as error:
        return render(request, "tasks/error.html", {"message": str(error)}, status=409)
    return redirect("external_work_detail", task_id=task_id, record_id=record.pk)
