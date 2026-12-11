from django.db import migrations, models
from django.db.models import F, Q


def reconcile_tasks(apps, schema_editor):
    task = apps.get_model("tasks", "Task")
    tasks = task.objects.using(schema_editor.connection.alias)
    tasks.filter(status__in=("ready", "done")).filter(
        Q(finished=True) | Q(stage="finished") | Q(status="done"),
    ).update(status="done", stage="finished")
    for row in tasks.filter(stage="finished").exclude(status="done").iterator():
        if row.approval_state == "plan_approved":
            stage = "review" if row.kind == "epic" else "testing"
        else:
            stage = "architect" if row.approval_state == "scope_approved" else "draft"
        tasks.filter(pk=row.pk).update(
            stage=stage,
            automatic_pause_reason=row.automatic_pause_reason or (
                "Inconsistent legacy completion metadata was repaired. Review before continuing the workflow."
            ),
            stage_version=F("stage_version") + 1,
        )


def restore_flags(apps, schema_editor):
    task = apps.get_model("tasks", "Task")
    tasks = task.objects.using(schema_editor.connection.alias)
    tasks.update(finished=False, acp_selection="auto")
    tasks.filter(status="done").update(finished=True)
    tasks.filter(selected_acp_endpoint__isnull=False).update(acp_selection="explicit")


class Migration(migrations.Migration):
    dependencies = [("tasks", "0030_task_model_selection")]

    operations = [
        migrations.RemoveConstraint(model_name="task", name="task_acp_selection_consistent"),
        migrations.RenameField(model_name="task", old_name="state", new_name="approval_state"),
        migrations.AlterField(
            model_name="task", name="version",
            field=models.PositiveIntegerField(
                "Content/evidence revision", default=0,
                help_text="Revision used to match runs and approvals to the task's current request and plan.",
            ),
        ),
        migrations.AlterField(
            model_name="task", name="stage_version",
            field=models.PositiveIntegerField(
                "Workflow/settings revision", default=0,
                help_text="Optimistic concurrency token for workflow and settings edits; independent of content evidence.",
            ),
        ),
        migrations.RunPython(reconcile_tasks, restore_flags),
        migrations.RemoveField(model_name="task", name="finished"),
        migrations.RemoveField(model_name="task", name="acp_selection"),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=Q(status="done", stage="finished") | (~Q(status="done") & ~Q(stage="finished")),
                name="task_completion_consistent",
            ),
        ),
    ]
