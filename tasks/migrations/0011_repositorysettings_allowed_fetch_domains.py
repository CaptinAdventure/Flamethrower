from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0010_worker_only"),
    ]

    operations = [
        migrations.AddField(
            model_name="repositorysettings",
            name="allowed_fetch_domains",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
