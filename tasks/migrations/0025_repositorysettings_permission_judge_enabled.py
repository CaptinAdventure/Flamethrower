from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tasks", "0024_workerpresence_metadata"),
    ]

    operations = [
        migrations.AddField(
            model_name="repositorysettings",
            name="permission_judge_enabled",
            field=models.BooleanField(default=False),
        ),
    ]
