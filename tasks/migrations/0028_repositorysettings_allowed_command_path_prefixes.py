from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0027_agentrun_project_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="repositorysettings",
            name="allowed_command_path_prefixes",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
