from django import forms
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from ..conversations import comments_query, create_comment, participant_data
from ..models import Task


class HumanCommentForm(forms.Form):
    subject = forms.CharField(max_length=200)
    body = forms.CharField(widget=forms.Textarea)
    reply_to = forms.IntegerField(required=False, min_value=1, label="Reply to comment ID")


@require_http_methods(["GET", "POST"])
def task_conversation(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    form = HumanCommentForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            create_comment(task, "Human", form.cleaned_data["subject"], form.cleaned_data["body"], form.cleaned_data["reply_to"])
        except ValueError as error:
            form.add_error(None, str(error))
        else:
            return redirect("task_conversation", task_id=task.pk)
    paginator = Paginator(comments_query(task), 50)
    page = paginator.get_page(request.GET.get("page", paginator.num_pages))
    participants = list(task.conversation_participants.order_by("-last_seen", "-id")[:101])
    return render(request, "tasks/conversation.html", {
        "task": task, "form": form, "comments": page,
        "participants": [participant_data(row) for row in participants[:100]],
        "participants_truncated": len(participants) > 100,
    }, status=400 if request.method == "POST" and form.errors else 200)
