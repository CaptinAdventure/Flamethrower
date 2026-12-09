from django.test import TestCase

from ..models import AcpEndpoint, LinkType, RepositorySettings, WorkType


class InitialDataTests(TestCase):
    def test_default_work_types_and_settings_are_available(self):
        self.assertEqual(
            list(WorkType.objects.order_by("id").values_list("title", flat=True)),
            ["Bug", "Enabler", "Story", "Improvement", "Task", "Sub-task",
             "Test", "Test Plan", "Test Execution", "Event"],
        )
        self.assertFalse(WorkType.objects.filter(description="").exists())
        self.assertEqual(WorkType.objects.get(is_default=True).title, "Task")
        self.assertEqual(LinkType.objects.count(), 4)
        self.assertTrue(RepositorySettings.objects.filter(pk=1).exists())
        self.assertIn({"server": "flamethrower", "tool": None}, RepositorySettings.objects.get(pk=1).allowed_mcp_tools)

    def test_new_database_has_no_preconfigured_endpoint(self):
        self.assertFalse(AcpEndpoint.objects.exists())

    def test_default_rule_migration_preserves_other_rules_and_is_idempotent(self):
        from importlib import import_module
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        settings = RepositorySettings.objects.get(pk=1)
        settings.allowed_mcp_tools = [{"server": "Other", "tool": "read"}]
        settings.save(update_fields=["allowed_mcp_tools"])
        migrate = import_module("tasks.migrations.0019_alter_repositorysettings_allowed_mcp_tools").add_flamethrower_rule
        migrate(apps, SimpleNamespace(connection=connection))
        migrate(apps, SimpleNamespace(connection=connection))
        settings.refresh_from_db()
        self.assertEqual(settings.allowed_mcp_tools, [
            {"server": "Other", "tool": "read"}, {"server": "flamethrower", "tool": None},
        ])
