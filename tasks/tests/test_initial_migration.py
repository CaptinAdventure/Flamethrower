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

    def test_new_database_has_no_preconfigured_endpoint(self):
        self.assertFalse(AcpEndpoint.objects.exists())
