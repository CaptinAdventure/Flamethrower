from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tasks", "0043_project_chat_sessions"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentrun",
            name="project_mode",
            field=models.CharField(
                choices=[("inquiry", "Inquiry"), ("planning", "Create and organize work"), ("chat", "Chat")],
                default="inquiry", max_length=16,
            ),
        ),
    ]
