from django.db import migrations
from django.db.models import F
from django.utils import timezone


def retire_epic_testing(apps, schema_editor):
    task = apps.get_model("tasks", "Task")
    run = apps.get_model("tasks", "AgentRun")
    event = apps.get_model("tasks", "RunEvent")
    approval = apps.get_model("tasks", "Approval")
    alias = schema_editor.connection.alias
    now = timezone.now()
    pending = run.objects.using(alias).filter(task__kind="epic", stage="testing", status="pending")
    ids = list(pending.values_list("pk", flat=True))
    message = "Epic Testing was removed; continuing to Review instead."
    pending.update(status="cancelled", finished_at=now, error=message)
    event.objects.using(alias).bulk_create([
        event(run_id=pk, kind="status", content=message) for pk in ids
    ])
    waiting = run.objects.using(alias).filter(
        status__in=("starting", "running", "waiting", "waiting_answer", "interrupted"),
    ).values_list("task_id", flat=True)
    epics = task.objects.using(alias).filter(kind="epic", stage="testing").exclude(
        pk__in=waiting.filter(task_id__isnull=False),
    )
    ids = list(epics.values_list("pk", flat=True))
    epics.update(stage="review", stage_version=F("stage_version") + 1, updated_at=now)
    approval.objects.using(alias).bulk_create([
        approval(
            task_id=pk, kind="stage",
            content="Epic Testing was removed. Continuing to Review; existing testing history is retained.",
        ) for pk in ids
    ])


class Migration(migrations.Migration):
    dependencies = [("tasks", "0031_task_consistency")]
    operations = [migrations.RunPython(retire_epic_testing, migrations.RunPython.noop)]
