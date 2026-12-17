import ipaddress
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from .task import Task
from ..tool_activity import sanitize_permission_decision, sanitize_tool_call, sanitize_tool_event


def validate_acp_host(value):
    """Validate addresses in historical migrations; live endpoints use worker IDs."""
    if value == "localhost":
        return
    try:
        address = ipaddress.ip_address(value)
    except ValueError as error:
        raise ValidationError("ACP hosts must be loopback IP addresses or localhost.") from error
    if not address.is_loopback:
        raise ValidationError("ACP hosts must be loopback IP addresses or localhost.")


class AcpEndpoint(models.Model):
    name = models.CharField(max_length=100, unique=True)
    worker_id = models.CharField(max_length=64, unique=True)
    priority = models.PositiveIntegerField(default=1)
    session_limit = models.PositiveIntegerField(default=5, validators=[MinValueValidator(1)])
    enabled = models.BooleanField(default=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    available_models = models.JSONField(default=list, blank=True)
    default_models = models.JSONField(default=dict, blank=True)
    models_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["priority", "id"]
        indexes = [
            models.Index(fields=["enabled", "priority", "id"], name="acp_enabled_priority_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(session_limit__gte=1), name="acp_session_limit_positive"),
        ]

    @property
    def address(self):
        return f"RabbitMQ worker {self.worker_id}"

    def clean(self):
        super().clean()
        from flamethrower.rabbit_transport import worker_queue

        try:
            worker_queue(self.worker_id)
        except ValueError as error:
            raise ValidationError({"worker_id": str(error)}) from error

    def __str__(self):
        return f"{self.name} ({self.address})"


class WorkerPresence(models.Model):
    worker_id = models.CharField(max_length=64, unique=True)
    instance_id = models.UUIDField()
    version = models.PositiveSmallIntegerField()
    session_limit = models.PositiveIntegerField(null=True, blank=True)
    os = models.CharField(max_length=64, null=True, blank=True)
    hostname = models.CharField(max_length=1024, null=True, blank=True)
    project_folder = models.TextField(null=True, blank=True)
    last_seen = models.DateTimeField()


class Approval(models.Model):
    class Kind(models.TextChoices):
        SCOPE = "scope", "Scope"
        PLAN = "plan", "Plan"
        COMBINED = "combined", "Request and plan"
        FINISH = "finish", "Task finished"
        STAGE = "stage", "Stage transition"
        PAUSE = "pause", "Workflow pause"

    task = models.ForeignKey(Task, related_name="approvals", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class AgentRun(models.Model):
    PROJECT = "project"

    class ProjectMode(models.TextChoices):
        INQUIRY = "inquiry", "Inquiry"
        PLANNING = "planning", "Create and organize work"
        CHAT = "chat", "Chat"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        STARTING = "starting", "Connecting"
        RUNNING = "running", "Running"
        WAITING = "waiting", "Waiting for permission"
        WAITING_ANSWER = "waiting_answer", "Waiting for human answer"
        COMPLETED = "completed", "Agent turn complete"
        INTERRUPTED = "interrupted", "Interrupted — outcome unverified"
        ACKNOWLEDGED = "acknowledged", "Interruption acknowledged"
        CANCELLED = "cancelled", "Cancelled before dispatch"

    ACTIVE = (Status.PENDING, Status.STARTING, Status.RUNNING, Status.WAITING, Status.WAITING_ANSWER)
    EXECUTING = (Status.STARTING, Status.RUNNING, Status.WAITING, Status.WAITING_ANSWER)
    task = models.ForeignKey(Task, related_name="runs", on_delete=models.CASCADE, null=True, blank=True)
    acp_endpoint = models.ForeignKey(
        AcpEndpoint, null=True, blank=True, on_delete=models.PROTECT, related_name="runs",
    )
    stage = models.CharField(max_length=16, choices=[*Task.Stage.choices, (PROJECT, "Project")], default=Task.Stage.DEVELOPER)
    project_mode = models.CharField(max_length=16, choices=ProjectMode.choices, default=ProjectMode.INQUIRY)
    brave_mode = models.BooleanField(default=False)
    work_cycle = models.PositiveIntegerField(default=0)
    task_version = models.PositiveIntegerField()
    request_snapshot = models.TextField()
    plan_snapshot = models.TextField()
    context_snapshot = models.TextField(blank=True)
    initial_prompt = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=32, choices=Status.choices, default=Status.PENDING)
    session_id = models.CharField(max_length=255, blank=True)
    model_id = models.CharField(max_length=512, blank=True)
    default_models_snapshot = models.JSONField(null=True, blank=True)
    worker_instance_id = models.UUIDField(null=True, blank=True)
    dispatch_after = models.DateTimeField(null=True, blank=True)
    acp_host = models.CharField(max_length=255, blank=True)
    acp_port = models.PositiveIntegerField(null=True, blank=True)
    stop_reason = models.CharField(max_length=255, blank=True)
    error = models.TextField(blank=True)
    deferred_tasks_warning = models.TextField(blank=True)
    cancel_requested = models.BooleanField(default=False)
    automation_processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["acp_endpoint", "status"], name="run_acp_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(Q(task__isnull=True, stage="project") | (Q(task__isnull=False) & ~Q(stage="project"))),
                name="run_project_task_consistent",
            ),
        ]


class ProjectChatSession(models.Model):
    title = models.CharField(max_length=200, default="New chat")
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]


class ProjectChatTurn(models.Model):
    session = models.ForeignKey(ProjectChatSession, on_delete=models.PROTECT, related_name="turns")
    run = models.OneToOneField(AgentRun, on_delete=models.PROTECT, related_name="chat_turn")
    sequence = models.PositiveIntegerField()
    user_message = models.TextField()
    idempotency_key = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sequence"]
        constraints = [
            models.UniqueConstraint(fields=["session", "sequence"], name="chat_turn_session_seq"),
            models.UniqueConstraint(fields=["session", "idempotency_key"], name="chat_turn_session_idem"),
        ]


class ACPUsageSnapshot(models.Model):
    run = models.OneToOneField(AgentRun, related_name="usage_snapshot", on_delete=models.CASCADE)
    cost_amount = models.DecimalField(max_digits=30, decimal_places=12, null=True, blank=True)
    cost_currency = models.CharField(max_length=3, null=True, blank=True)
    context_used = models.PositiveBigIntegerField(null=True, blank=True)
    context_size = models.PositiveBigIntegerField(null=True, blank=True)
    total_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    input_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    output_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    thought_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    cached_read_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    cached_write_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    context_reported_at = models.DateTimeField(null=True, blank=True)
    cost_reported_at = models.DateTimeField(null=True, blank=True)
    tokens_reported_at = models.DateTimeField(null=True, blank=True)


class DeferredTask(models.Model):
    source_run = models.ForeignKey(AgentRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="deferred_tasks")
    source_task = models.ForeignKey(Task, null=True, blank=True, on_delete=models.SET_NULL, related_name="deferred_followups")
    task = models.OneToOneField(Task, on_delete=models.CASCADE, related_name="deferred_origin")
    position = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source_run", "position"], name="unique_deferred_task_position"),
        ]
        ordering = ["position"]


class ArchitectCheck(models.Model):
    run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name="architect_checks")
    position = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=200)
    question = models.TextField()
    context = models.TextField()
    resolved = models.BooleanField(default=False)

    class Meta:
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["run", "position"], name="unique_architect_check_position")]


class ArchitectCheckDecision(models.Model):
    proposal_check = models.ForeignKey(ArchitectCheck, on_delete=models.CASCADE, related_name="decisions")
    note = models.TextField()
    action = models.CharField(max_length=16)
    resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class ArchitectInvestigation(models.Model):
    proposal_check = models.ForeignKey(ArchitectCheck, null=True, on_delete=models.SET_NULL, related_name="investigations")
    run = models.OneToOneField(AgentRun, on_delete=models.PROTECT, related_name="architect_investigation")
    direction = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class ExternalWorkRecord(models.Model):
    class Outcome(models.TextChoices):
        PENDING = "pending", "Pending human confirmation"
        ACCEPTED = "accepted", "Confirmed"
        REJECTED = "rejected", "Rejected"

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="external_work_records")
    task_version = models.PositiveIntegerField()
    stage_version = models.PositiveIntegerField()
    work_cycle = models.PositiveIntegerField()
    source_stage = models.CharField(max_length=16)
    source_state = models.CharField(max_length=32)
    source_status = models.CharField(max_length=16)
    submitted_by = models.CharField(max_length=16)
    payload = models.JSONField()
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]


class GateDecision(models.Model):
    class Result(models.TextChoices):
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        UNVERIFIED = "unverified", "NOT_YET_VERIFIED"

    task = models.ForeignKey(Task, related_name="gate_decisions", on_delete=models.CASCADE)
    source_run = models.ForeignKey(AgentRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="accepted_decisions")
    stage = models.CharField(max_length=16, choices=Task.Stage.choices)
    task_version = models.PositiveIntegerField()
    work_cycle = models.PositiveIntegerField(default=0)
    result = models.CharField(max_length=16, choices=Result.choices)
    evidence = models.TextField()
    waiver = models.TextField(blank=True)
    advanced = models.BooleanField(default=False)
    automatic = models.BooleanField(default=False)
    recorded_by = models.CharField(max_length=16, default="human")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class RunEvent(models.Model):
    run = models.ForeignKey(AgentRun, related_name="events", on_delete=models.CASCADE)
    kind = models.CharField(max_length=64)
    tool_call_id = models.TextField(null=True, blank=True)
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["run", "tool_call_id"], name="run_tool_call_unique"),
        ]

    def save(self, *args, **kwargs):
        content = self.content
        if self.kind == "tool":
            self.content = sanitize_tool_event(self.content)
        elif self.kind == "permission decision":
            self.content = sanitize_permission_decision(self.content)
        if self.content != content:
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"content"}
        super().save(*args, **kwargs)


class AgentLinkProposal(models.Model):
    class Outcome(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Rejected"

    run = models.ForeignKey(AgentRun, related_name="link_proposals", on_delete=models.CASCADE)
    source = models.ForeignKey(Task, related_name="+", on_delete=models.CASCADE)
    target = models.ForeignKey(Task, related_name="+", on_delete=models.CASCADE)
    link_type = models.ForeignKey("tasks.LinkType", on_delete=models.PROTECT)
    source_version = models.PositiveIntegerField()
    target_version = models.PositiveIntegerField()
    outward_description = models.CharField(max_length=100)
    inward_description = models.CharField(max_length=100)
    reason = models.TextField()
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source=models.F("target")), name="proposal_no_self"),
            models.UniqueConstraint(fields=["run", "source", "target", "link_type"], name="proposal_unique_per_run"),
        ]


class PermissionRequest(models.Model):
    run = models.ForeignKey(AgentRun, related_name="permissions", on_delete=models.CASCADE)
    tool_call = models.JSONField()
    options = models.JSONField()
    selected_option = models.CharField(max_length=255, blank=True)
    resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        sanitized = sanitize_tool_call(self.tool_call)
        if sanitized != self.tool_call:
            self.tool_call = sanitized
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"tool_call"}
        super().save(*args, **kwargs)


class AgentQuestion(models.Model):
    class Outcome(models.TextChoices):
        PENDING = "pending", "Pending"
        ANSWERED = "answered", "Answered"
        CANCELLED = "cancelled", "Cancelled"
        OVERRIDDEN = "overridden", "Completion requested by human"

    run = models.ForeignKey(AgentRun, related_name="questions", on_delete=models.CASCADE)
    message = models.TextField()
    schema = models.JSONField()
    source = models.CharField(max_length=16)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.PENDING)
    answer = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    answered_at = models.DateTimeField(null=True, blank=True)
