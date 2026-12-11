from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0026_remove_repositorysettings_permission_judge_enabled"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentrun",
            name="project_mode",
            field=models.CharField(
                choices=[("inquiry", "Inquiry"), ("planning", "Create and organize work")],
                default="inquiry", max_length=16,
            ),
        ),
    ]
