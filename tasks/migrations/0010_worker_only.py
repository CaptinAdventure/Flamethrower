import django.core.validators
from django.db import migrations, models


def retire_direct_endpoints(apps, schema_editor):
    Endpoint = apps.get_model("tasks", "AcpEndpoint")
    Run = apps.get_model("tasks", "AgentRun")
    database = schema_editor.connection.alias
    endpoints = Endpoint.objects.using(database)
    runs = Run.objects.using(database)
    used_ids = set(endpoints.filter(transport="rabbitmq").values_list("worker_id", flat=True))
    for endpoint in endpoints.exclude(transport="rabbitmq").order_by("pk"):
        worker_id = f"retired-endpoint-{endpoint.pk}"
        while worker_id in used_ids:
            worker_id += "-"
        used_ids.add(worker_id)
        runs.filter(acp_endpoint_id=endpoint.pk, acp_host="").update(acp_host=endpoint.host)
        runs.filter(acp_endpoint_id=endpoint.pk, acp_port__isnull=True).update(acp_port=endpoint.port)
        endpoints.filter(pk=endpoint.pk).update(
            worker_id=worker_id, enabled=False, last_checked_at=None, last_success_at=None,
            last_error=(
                f"Direct ACP endpoint {endpoint.host}:{endpoint.port} retired. "
                "Configure a RabbitMQ worker ID and enable this endpoint before checking its connection."
            ),
        )
    endpoints.update(session_limit=1)


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0009_rabbitmq_endpoints"),
    ]

    operations = [
        migrations.RunPython(retire_direct_endpoints),
        migrations.RemoveConstraint(
            model_name="acpendpoint",
            name="acp_port_valid_range",
        ),
        migrations.RemoveField(model_name="acpendpoint", name="host"),
        migrations.RemoveField(model_name="acpendpoint", name="port"),
        migrations.RemoveField(model_name="acpendpoint", name="transport"),
        migrations.RemoveField(model_name="agentrun", name="recovery_pending"),
        migrations.AlterField(
            model_name="acpendpoint",
            name="session_limit",
            field=models.PositiveIntegerField(
                default=1,
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(1)],
            ),
        ),
        migrations.AlterField(
            model_name="acpendpoint",
            name="worker_id",
            field=models.CharField(max_length=64, unique=True),
        ),
    ]
