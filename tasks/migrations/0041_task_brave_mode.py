from django.db import migrations


def preserve_brave_mode(apps, schema_editor):
    Task = apps.get_model("tasks", "Task")
    AgentRun = apps.get_model("tasks", "AgentRun")
    active = {"pending", "starting", "running", "waiting", "waiting_answer"}
    tasks = {task.pk: task for task in Task.objects.only("pk", "parent_id", "brave_mode")}
    latest = {}
    for task_id, status, cancel_requested, brave_mode in (
            AgentRun.objects.filter(task_id__isnull=False).order_by("-pk")
                    .values_list("task_id", "status", "cancel_requested", "brave_mode").iterator()
    ):
        latest.setdefault(task_id, (status, cancel_requested, brave_mode))
    children = {}
    for task in tasks.values():
        children.setdefault(task.parent_id, []).append(task)
    pending = list(children.get(None, []))
    seen = set()
    while pending:
        task = pending.pop()
        if task.pk in seen:
            continue
        seen.add(task.pk)
        run = latest.get(task.pk)
        if run and run[0] in active and not run[1]:
            task.brave_mode = run[2]
        elif task.parent_id in tasks and tasks[task.parent_id].brave_mode:
            task.brave_mode = True
        Task.objects.filter(pk=task.pk).update(brave_mode=task.brave_mode)
        pending.extend(children.get(task.pk, []))


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0040_epic_brave_mode_inheritance"),
    ]

    operations = [
        migrations.RenameField(
            model_name="task",
            old_name="inherit_brave_mode_to_children",
            new_name="brave_mode",
        ),
        migrations.RunPython(preserve_brave_mode, migrations.RunPython.noop),
    ]
