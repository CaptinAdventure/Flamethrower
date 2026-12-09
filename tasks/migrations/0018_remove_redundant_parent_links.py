from django.db import migrations
from django.db.models import F, Q


def remove_redundant_links(apps, schema_editor):
    TaskLink = apps.get_model("tasks", "TaskLink")
    TaskLinkEvent = apps.get_model("tasks", "TaskLinkEvent")
    alias = schema_editor.connection.alias
    links = TaskLink.objects.using(alias).filter(
        Q(source__parent_id=F("target_id")) | Q(target__parent_id=F("source_id")),
        link_type__is_dependency=False,
    ).select_related("source", "target", "link_type")
    for link in links.iterator():
        TaskLinkEvent.objects.using(alias).create(
            source_id=link.source_id, target_id=link.target_id, action="unlinked",
            source_title=link.source.title, target_title=link.target.title,
            outward_description=link.link_type.outward_description,
            inward_description=link.link_type.inward_description,
        )
        link.delete(using=alias)


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0017_alter_epicbreakdownlink_link_and_more"),
    ]

    operations = [
        migrations.RunPython(remove_redundant_links, migrations.RunPython.noop),
    ]
