from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tasks", "0023_agentrun_dispatch_after_agentrun_worker_instance_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="workerpresence",
            name="os",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="workerpresence",
            name="hostname",
            field=models.CharField(blank=True, max_length=1024, null=True),
        ),
        migrations.AddField(
            model_name="workerpresence",
            name="project_folder",
            field=models.TextField(blank=True, null=True),
        ),
    ]
