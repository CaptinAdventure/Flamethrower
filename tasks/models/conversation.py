import uuid

from django.db import models


def new_nickname():
    return f"agent-{uuid.uuid4().hex}"


class ConversationParticipant(models.Model):
    task = models.ForeignKey("tasks.Task", on_delete=models.CASCADE, related_name="conversation_participants")
    run = models.ForeignKey("tasks.AgentRun", on_delete=models.SET_NULL, null=True, blank=True, related_name="conversation_participants")
    nickname = models.CharField(max_length=38, default=new_nickname, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    cursor = models.PositiveBigIntegerField(default=0)


class TaskComment(models.Model):
    task = models.ForeignKey("tasks.Task", on_delete=models.CASCADE, related_name="comments")
    participant = models.ForeignKey(ConversationParticipant, null=True, blank=True, on_delete=models.SET_NULL)
    run = models.ForeignKey("tasks.AgentRun", on_delete=models.SET_NULL, null=True, blank=True, related_name="conversation_comments")
    sender = models.CharField(max_length=100)
    subject = models.CharField(max_length=200)
    body = models.TextField()
    reply_to = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="replies")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["task", "id"])]


class CommentReceipt(models.Model):
    comment = models.ForeignKey(TaskComment, on_delete=models.CASCADE, related_name="receipts")
    participant = models.ForeignKey(ConversationParticipant, on_delete=models.CASCADE)
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["comment", "participant"], name="unique_comment_receipt")]
