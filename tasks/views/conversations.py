from django import forms
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from ..attachments import store_visual_attachment
from ..conversations import comments_query, create_comment, participant_data
from ..forms.task import ImageUploadField
from ..models import Task


class HumanCommentForm(forms.Form):
    subject = forms.CharField(max_length=200)
    body = forms.CharField(widget=forms.Textarea)
    reply_to = forms.IntegerField(required=False, min_value=1, label="Reply to comment ID")
    image = ImageUploadField(label="Screenshot", required=False)


def conversation_context(task, page_number=None, form=None):
    paginator = Paginator(comments_query(task), 50)
    participants = list(task.conversation_participants.select_related("run").order_by("-last_seen", "-id")[:101])
    return {
        "form": form if form is not None else HumanCommentForm(),
        "comments": paginator.get_page(page_number or paginator.num_pages),
        "participants": [participant_data(row) for row in participants[:100]],
        "participants_truncated": len(participants) > 100,
    }


@require_http_methods(["GET", "POST"])
def task_conversation(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    form = HumanCommentForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                comment = create_comment(
                    task, "Human", form.cleaned_data["subject"], form.cleaned_data["body"],
                    form.cleaned_data["reply_to"],
                )
                if form.cleaned_data["image"] is not None:
                    store_visual_attachment(task, form.cleaned_data["image"], comment=comment)
        except ValueError as error:
            form.add_error(None, str(error))
        else:
            if request.POST.get("return_to") == "detail":
                return redirect(f"{reverse('task_detail', args=[task.pk])}#conversation")
            return redirect("task_conversation", task_id=task.pk)
    if request.method == "POST" and request.POST.get("conversation_submit") == "1":
        from .detail import task_detail

        return task_detail(request, task.pk, conversation_form=form)
    return render(request, "tasks/conversation.html", {
        "task": task, **conversation_context(task, request.GET.get("page"), form),
    }, status=400 if request.method == "POST" and form.errors else 200)
