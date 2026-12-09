from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0011_repositorysettings_allowed_fetch_domains")]

    operations = [
        migrations.CreateModel(
            name="WorkerPresence",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("worker_id", models.CharField(max_length=64, unique=True)),
                ("instance_id", models.UUIDField()),
                ("version", models.PositiveSmallIntegerField()),
                ("last_seen", models.DateTimeField()),
            ],
        ),
    ]
