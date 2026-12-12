from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F, Max

from .work_type import default_work_type_id


def completion_updates(values):
    values = dict(values)
    if values.get("status") == Task.Status.DONE:
        values["stage"] = Task.Stage.FINISHED
    elif values.get("stage") == Task.Stage.FINISHED:
        raise ValidationError({"stage": "Only Done tasks can be in the Finished stage."})
    return values


class TaskQuerySet(models.QuerySet):
    def update(self, **kwargs):
        return super().update(**completion_updates(kwargs))


class Task(models.Model):
    objects = TaskQuerySet.as_manager()

    class Kind(models.TextChoices):
        EPIC = "epic", "Epic"
        TASK = "task", "Task"

    class AcpSelection(models.TextChoices):
        AUTO = "auto", "Automatic — highest-priority available ACP"
        EXPLICIT = "explicit", "Use selected ACP"

    class Status(models.TextChoices):
        NON_ACCEPTED = "non_accepted", "Non-Accepted"
        READY = "ready", "Ready"
        BLOCKED = "blocked", "Blocked"
        ABANDONED = "abandoned", "Abandoned"
        DONE = "done", "Done"

    class Severity(models.TextChoices):
        BLOCKER = "blocker", "Blocker"
        CRITICAL = "critical", "Critical"
        MAJOR = "major", "Major"
        MINOR = "minor", "Minor"
        TRIVIAL = "trivial", "Trivial"

    class IndexingStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        DONE = "DONE", "Done"
        FAILED = "FAILED", "Failed"

    class ApprovalState(models.TextChoices):
        DRAFT = "draft", "Planning"
        SCOPE_APPROVED = "scope_approved", "Planning"
        PLAN_APPROVED = "plan_approved", "Plan approved"

    class Stage(models.TextChoices):
        DRAFT = "draft", "Draft"
        ARCHITECT = "architect", "Architect"
        BREAKDOWN = "breakdown", "Breakdown"
        IMPLEMENTATION = "implementation", "Implementation"
        DEVELOPER = "developer", "Developer"
        TESTING = "testing", "Testing"
        REVIEW = "review", "Review"
        FINISHED = "finished", "Finished"

    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.TASK)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    title = models.CharField(max_length=200)
    work_type = models.ForeignKey("tasks.WorkType", on_delete=models.PROTECT, default=default_work_type_id)
    priority = models.PositiveIntegerField(default=0)
    severity = models.CharField(max_length=16, choices=Severity.choices, default=Severity.MAJOR)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.READY)
    blocked_reason = models.TextField(blank=True)
    request = models.TextField()
    plan = models.TextField(blank=True)
    approval_state = models.CharField(max_length=32, choices=ApprovalState.choices, default=ApprovalState.DRAFT)
    stage = models.CharField(max_length=16, choices=Stage.choices, default=Stage.DRAFT)
    stage_version = models.PositiveIntegerField(
        "Workflow/settings revision", default=0,
        help_text="Optimistic concurrency token for workflow and settings edits; independent of content evidence.",
    )
    work_cycle = models.PositiveIntegerField(default=0)
    rework_note = models.TextField(blank=True)
    automatic_pause_reason = models.TextField(blank=True)
    brave_mode = models.BooleanField(default=False)
    automatic_gate_returns = models.JSONField(default=dict, blank=True)
    selected_acp_endpoint = models.ForeignKey(
        "tasks.AcpEndpoint", null=True, blank=True, on_delete=models.PROTECT, related_name="selected_tasks",
    )
    model_id = models.CharField(max_length=512, blank=True)
    model_endpoint = models.ForeignKey(
        "tasks.AcpEndpoint", null=True, blank=True, on_delete=models.PROTECT, related_name="model_tasks",
    )
    version = models.PositiveIntegerField(
        "Content/evidence revision", default=0,
        help_text="Revision used to match runs and approvals to the task's current request and plan.",
    )
    relates_indexing = models.CharField(max_length=16, choices=IndexingStatus.choices, default=IndexingStatus.PENDING)
    indexing_revision = models.PositiveIntegerField(default=0)
    indexing_error = models.TextField(blank=True)
    embedding = models.JSONField(null=True, blank=True)
    suggested_work_type = models.ForeignKey(
        "tasks.WorkType", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    work_type_suggestion_signature = models.CharField(max_length=64, blank=True)
    work_type_suggestion_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(parent=models.F("id")),
                name="task_no_self_parent",
            ),
            models.CheckConstraint(
                condition=(
                        models.Q(status="done", stage="finished")
                        | (~models.Q(status="done") & ~models.Q(stage="finished"))
                ),
                name="task_completion_consistent",
            ),
            models.CheckConstraint(
                condition=(
                        models.Q(model_id="", model_endpoint__isnull=True)
                        | (~models.Q(model_id="") & models.Q(model_endpoint__isnull=False))
                ),
                name="task_model_selection_consistent",
            ),
        ]

    def clean(self):
        super().clean()
        self.stage = completion_updates({"status": self.status, "stage": self.stage})["stage"]
        parent_id = self.parent_id
        seen = set()
        while parent_id is not None:
            if parent_id == self.pk or parent_id in seen:
                raise ValidationError({"parent": "Task hierarchy cannot contain a cycle."})
            seen.add(parent_id)
            parent_id = Task.objects.filter(pk=parent_id).values_list("parent_id", flat=True).first()

    def is_stale(self, version, stage_version):
        """Whether submitted version tokens (ints or raw POST strings) no longer match this task."""
        return str(self.version) != str(version) or str(self.stage_version) != str(stage_version)

    @property
    def finished(self):
        return self.status == self.Status.DONE

    @property
    def acp_selection(self):
        return self.AcpSelection.EXPLICIT if self.selected_acp_endpoint_id else self.AcpSelection.AUTO

    def save(self, *args, **kwargs):
        self.stage = completion_updates({"status": self.status, "stage": self.stage})["stage"]
        if kwargs.get("update_fields") is not None and "status" in kwargs["update_fields"]:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"stage"}
        if self._state.adding:
            with transaction.atomic():
                if self.parent_id:
                    parent = Task.objects.select_for_update().get(pk=self.parent_id)
                    Task.objects.filter(pk=parent.pk).update(brave_mode=F("brave_mode"))
                    parent.refresh_from_db(fields=["brave_mode"])
                    self.brave_mode = parent.brave_mode
                if not self.priority:
                    self.priority = next_priority()
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)


def next_priority():
    return (Task.objects.aggregate(value=Max("priority"))["value"] or 0) + 1
