from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.models import F, Q

from .task import Task


class LinkType(models.Model):
    name = models.CharField(max_length=100, unique=True)
    outward_description = models.CharField(max_length=100)
    inward_description = models.CharField(max_length=100)
    is_dependency = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["is_dependency"], condition=Q(is_dependency=True), name="one_dependency_link_type"),
        ]

    def __str__(self):
        return self.name


class TaskLink(models.Model):
    link_type = models.ForeignKey(LinkType, on_delete=models.PROTECT, related_name="task_links")
    source = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="outgoing_links")
    target = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="incoming_links")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source=F("target")), name="task_link_no_self"),
            models.UniqueConstraint(fields=["link_type", "source", "target"], name="task_link_unique"),
        ]

    def record_event(self, action):
        TaskLinkEvent.objects.create(
            source=self.source, target=self.target, action=action,
            source_title=self.source.title, target_title=self.target.title,
            outward_description=self.link_type.outward_description,
            inward_description=self.link_type.inward_description,
        )

    def save(self, *args, **kwargs):
        blocking_run_id = kwargs.pop("blocking_run_id", None)
        creating = self._state.adding
        with transaction.atomic():
            if creating and not self.link_type.is_dependency and Task.objects.filter(
                    Q(pk=self.source_id, parent_id=self.target_id) | Q(pk=self.target_id, parent_id=self.source_id),
            ).exists():
                raise ValidationError("Parent and child tasks already have a hierarchy relationship.")
            if creating and self.link_type.is_dependency:
                from ..breakdown import dependency_cycle
                from ..dependencies import TERMINAL
                from .workflow import AgentRun

                if connection.vendor == "sqlite":
                    Task.objects.filter(pk__in=[self.source_id, self.target_id]).update(priority=F("priority"))
                if self.source_id == self.target_id or dependency_cycle(self.source_id, self.target_id):
                    raise ValidationError("Dependencies cannot contain a cycle.")
                source_status = Task.objects.values_list("status", flat=True).get(pk=self.source_id)
                target = Task.objects.get(pk=self.target_id)
                unsafe_statuses = (*AgentRun.EXECUTING, AgentRun.Status.INTERRUPTED)
                unsafe_runs = target.runs.filter(status__in=unsafe_statuses)
                if blocking_run_id and source_status not in TERMINAL:
                    run = AgentRun.objects.select_for_update().filter(
                        pk=blocking_run_id, task_id=target.pk, status__in=AgentRun.EXECUTING,
                        cancel_requested=False,
                    ).first()
                    if run and not unsafe_runs.exclude(pk=run.pk).exists() and not (
                            target.kind == Task.Kind.EPIC and target.children.filter(
                        runs__status__in=unsafe_statuses,
                    ).exists()
                    ):
                        from .workflow import RunEvent

                        run.cancel_requested = True
                        run.save(update_fields=["cancel_requested"])
                        RunEvent.objects.create(
                            run=run, kind="status",
                            content=f"Cancellation requested because task #{self.source_id} is a prerequisite.",
                        )
                        unsafe_runs = unsafe_runs.exclude(pk=run.pk)
                if source_status not in TERMINAL and (
                        unsafe_runs.exists()
                        or (target.kind == Task.Kind.EPIC and target.children.filter(
                    runs__status__in=unsafe_statuses,
                ).exists())
                ):
                    raise ValidationError(
                        "Stop the dependent task and its running Epic children, and acknowledge interrupted runs, before adding an unresolved prerequisite.")
            super().save(*args, **kwargs)
            if creating:
                self.record_event(TaskLinkEvent.Action.LINKED)

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            dependent_id = self.target_id if self.link_type.is_dependency else None
            self.record_event(TaskLinkEvent.Action.UNLINKED)
            result = super().delete(*args, **kwargs)
            if dependent_id:
                from ..dependencies import wake_task

                transaction.on_commit(lambda: wake_task(dependent_id))
            return result


class TaskLinkEvent(models.Model):
    class Action(models.TextChoices):
        LINKED = "linked", "Linked"
        UNLINKED = "unlinked", "Unlinked"

    source = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="outgoing_link_events")
    target = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="incoming_link_events")
    source_title = models.CharField(max_length=200)
    target_title = models.CharField(max_length=200)
    outward_description = models.CharField(max_length=100)
    inward_description = models.CharField(max_length=100)
    action = models.CharField(max_length=16, choices=Action.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class EpicBreakdownLink(models.Model):
    epic = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="breakdown_links")
    link = models.ForeignKey(TaskLink, on_delete=models.CASCADE, related_name="breakdown_origins")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["epic", "link"], name="unique_epic_breakdown_link"),
        ]


class SimilaritySettings(models.Model):
    threshold = models.FloatField(default=0.75)
    max_results = models.PositiveSmallIntegerField(default=5)
    max_tokens = models.PositiveSmallIntegerField(default=512)

    class Meta:
        verbose_name = "similarity settings"
        verbose_name_plural = "similarity settings"

    def __str__(self):
        return "Similarity settings"


def default_mcp_rules():
    return [{"server": "flamethrower", "tool": None}]


class RepositorySettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    tooling = models.TextField(
        blank=True, max_length=4000,
        help_text="Project-approved commands, reusable script paths, artifact locations and known pitfalls. Maximum 4000 characters.",
    )
    allow_safe_operations = models.BooleanField(default=False)
    safe_read_paths = models.JSONField(default=list, blank=True)
    allowed_command_prefixes = models.JSONField(default=list, blank=True)
    worker_allowed_command_prefixes = models.JSONField(default=list, blank=True)
    allowed_command_path_prefixes = models.JSONField(default=dict, blank=True)
    allowed_mcp_tools = models.JSONField(default=default_mcp_rules, blank=True)
    allowed_fetch_domains = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="repository_settings_singleton"),
        ]

    def __str__(self):
        return "Repository settings"


class ToolingProposal(models.Model):
    class Outcome(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    source_run = models.ForeignKey(
        "tasks.AgentRun", null=True, blank=True, on_delete=models.SET_NULL, related_name="tooling_proposals",
    )
    purpose = models.CharField(max_length=200)
    command = models.TextField(max_length=1000)
    usage = models.TextField(max_length=1000)
    pitfalls = models.TextField(max_length=1000, blank=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.PENDING)
    reviewed_entry = models.TextField(max_length=4000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]

    @property
    def suggested_entry(self):
        entry = f"## {self.purpose}\n\nCommand or script:\n{self.command}\n\nUsage:\n{self.usage}"
        if self.pitfalls:
            entry += f"\n\nPitfalls:\n{self.pitfalls}"
        return entry


class DismissedSuggestion(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="dismissed_suggestions")
    candidate = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="+")
    task_revision = models.PositiveIntegerField()
    candidate_revision = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "candidate"], name="unique_dismissed_suggestion"),
        ]
