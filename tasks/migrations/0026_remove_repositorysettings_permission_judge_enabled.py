from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("tasks", "0025_repositorysettings_permission_judge_enabled"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="repositorysettings",
            name="permission_judge_enabled",
        ),
    ]
