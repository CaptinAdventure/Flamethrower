from datetime import timedelta

from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ACPUsageSnapshot, AgentRun, Approval, ArchitectCheck, ArchitectInvestigation,
    GateDecision, PermissionRequest, RepositorySettings, RunEvent, Task,
)


class DatabasePageTests(TestCase):
    def setUp(self):
        self.url = reverse("database_maintenance")
        self.old = timezone.now() - timedelta(days=20)

    def run_for(self, task=None, *, status=AgentRun.Status.COMPLETED, version=0, cycle=0):
        return AgentRun.objects.create(
            task=task, stage=Task.Stage.DEVELOPER if task else AgentRun.PROJECT,
            task_version=version, work_cycle=cycle, status=status,
            request_snapshot="request", plan_snapshot="plan", finished_at=self.old,
        )

    def test_database_details_and_maintenance_require_post_and_csrf(self):
        page = self.client.get(reverse("database_settings"))
        self.assertContains(page, "Database file sizes")
        self.assertContains(page, "Free pages")
        self.assertContains(page, reverse("database_settings"))
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, {"action": "preview_cleanup", "days": 10}).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "preview_cleanup", "days": 0}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "invalid"}).status_code, 400)

    def test_cleanup_deletes_eligible_history_and_preserves_live_work(self):
        task = Task.objects.create(title="Open", request="request", version=1, work_cycle=1)
        historical = self.run_for(task)
        current = self.run_for(task, version=1, cycle=1)
        project = self.run_for()
        RunEvent.objects.create(run=historical, kind="message", content="history")
        ACPUsageSnapshot.objects.create(run=project, total_tokens=10)
        active_task = Task.objects.create(title="Active", request="request")
        protected = self.run_for(active_task)
        self.run_for(active_task, status=AgentRun.Status.RUNNING)
        interrupted_task = Task.objects.create(title="Interrupted", request="request")
        interrupted_history = self.run_for(interrupted_task)
        self.run_for(interrupted_task, status=AgentRun.Status.INTERRUPTED)
        pending = self.run_for()
        PermissionRequest.objects.create(run=pending, tool_call={}, options=[])
        investigation = self.run_for()
        proposal = self.run_for()
        check = ArchitectCheck.objects.create(run=proposal, position=1, title="Check", question="?", context="")
        ArchitectInvestigation.objects.create(proposal_check=check, run=investigation)
        old_gate = GateDecision.objects.create(task=task, stage=Task.Stage.TESTING, task_version=0, work_cycle=0, result="passed")
        current_gate = GateDecision.objects.create(task=task, source_run=historical, stage=Task.Stage.TESTING, task_version=1, work_cycle=1, result="passed")
        approval = Approval.objects.create(task=task, kind=Approval.Kind.PLAN, content="approved")
        GateDecision.objects.filter(pk__in=[old_gate.pk, current_gate.pk]).update(created_at=self.old)
        Approval.objects.filter(pk=approval.pk).update(created_at=self.old)

        preview = self.client.post(self.url, {"action": "preview_cleanup", "days": 10})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(dict(preview.context["counts"])["Runs"], 2)
        self.assertEqual(dict(preview.context["counts"])["Usage records"], 1)
        self.assertEqual(dict(preview.context["counts"])["Retained gate run references cleared"], 1)
        response = self.client.post(self.url, {
            "action": "cleanup", "token": preview.context["token"], "confirmation": "DELETE",
        })
        self.assertRedirects(response, reverse("database_settings"))
        self.assertFalse(AgentRun.objects.filter(pk__in=[historical.pk, project.pk]).exists())
        self.assertFalse(RunEvent.objects.filter(run=historical).exists())
        self.assertFalse(ACPUsageSnapshot.objects.filter(run=project).exists())
        self.assertFalse(GateDecision.objects.filter(pk=old_gate.pk).exists())
        self.assertFalse(Approval.objects.filter(pk=approval.pk).exists())
        self.assertTrue(GateDecision.objects.filter(pk=current_gate.pk).exists())
        current_gate.refresh_from_db()
        self.assertIsNone(current_gate.source_run_id)
        for run in (current, protected, interrupted_history, pending, investigation, proposal):
            self.assertTrue(AgentRun.objects.filter(pk=run.pk).exists(), run.pk)

    def test_cleanup_rejects_stale_preview_and_invalid_confirmation(self):
        run = self.run_for()
        preview = self.client.post(self.url, {"action": "preview_cleanup", "days": 10})
        token = preview.context["token"]
        self.assertEqual(self.client.post(self.url, {"action": "cleanup", "token": token, "confirmation": ""}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "cleanup", "token": token + "invalid", "confirmation": "DELETE"}).status_code, 400)
        RunEvent.objects.create(run=run, kind="message", content="new")
        response = self.client.post(self.url, {"action": "cleanup", "token": token, "confirmation": "DELETE"})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(AgentRun.objects.filter(pk=run.pk).exists())


class DatabaseMaintenanceTests(TransactionTestCase):
    def setUp(self):
        RepositorySettings.objects.get_or_create(pk=1)

    def test_optimize_and_compact(self):
        url = reverse("database_maintenance")
        for operation in ("optimize", "compact"):
            with self.subTest(operation=operation):
                self.assertEqual(self.client.post(url, {"action": f"preview_{operation}"}).status_code, 200)
                self.assertRedirects(self.client.post(url, {"action": operation}), reverse("database_settings"))
