from django.db import migrations


def normalize_priorities(apps, schema_editor):
    task_model = apps.get_model("tasks", "Task")
    tasks = list(task_model.objects.using(schema_editor.connection.alias).order_by("priority", "pk"))
    for priority, task in enumerate(tasks, 1):
        task.priority = priority
    task_model.objects.using(schema_editor.connection.alias).bulk_update(tasks, ["priority"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0019_alter_repositorysettings_allowed_mcp_tools"),
    ]

    operations = [
        migrations.RunPython(normalize_priorities, migrations.RunPython.noop),
    ]
