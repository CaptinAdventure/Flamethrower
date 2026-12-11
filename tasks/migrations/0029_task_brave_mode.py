from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0028_repositorysettings_allowed_command_path_prefixes"),
    ]

    operations = [
        migrations.AddField(
            model_name="task",
            name="brave_mode",
            field=models.BooleanField(default=False),
        ),
    ]
