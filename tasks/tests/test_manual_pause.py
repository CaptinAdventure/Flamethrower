from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse

from .fake_worker import register_test_presence
from ..acp import AcpUnavailable, create_run
from ..agent_scheduler import claim_next_run
from ..automation import continue_automatic_run, continue_automatic_task
from ..models import AcpEndpoint, AgentRun, Approval, RunEvent, Task
from ..questions import TEXT_SCHEMA, answer_question, create_question


class ManualPauseTests(TestCase):
    def setUp(self):
        self.parent = Task.objects.create(title="Parent", request="Work", kind=Task.Kind.EPIC)
        self.child = Task.objects.create(title="Child", request="Work", parent=self.parent)
        self.grandchild = Task.objects.create(title="Grandchild", request="Work", parent=self.child)

    def set_pause(self, task, paused):
        task.refresh_from_db()
        return self.client.post(reverse("set_workflow_pause", args=[task.pk]), {
            "version": task.version, "stage_version": task.stage_version, "paused": str(int(paused)),
        })

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_subtree_pause_and_resume_preserves_other_holds(self, wake):
        self.child.automatic_pause_reason = "Review required"
        self.child.save(update_fields=["automatic_pause_reason"])
        self.assertEqual(self.set_pause(self.parent, True).status_code, 302)
        for task in (self.parent, self.child, self.grandchild):
            task.refresh_from_db()
            self.assertTrue(task.manual_paused)
        new_child = Task.objects.create(title="New child", request="Work", parent=self.child)
        self.assertTrue(new_child.manual_paused)
        self.assertEqual(self.set_pause(self.child, False).status_code, 409)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.set_pause(self.parent, False).status_code, 302)
        for task in (self.parent, self.child, self.grandchild, new_child):
            task.refresh_from_db()
            self.assertFalse(task.manual_paused)
        self.assertEqual(self.child.automatic_pause_reason, "Review required")
        self.assertEqual(self.child.approvals.filter(kind=Approval.Kind.PAUSE).count(), 2)
        wake.assert_called()

    def test_pause_keeps_active_and_queued_runs_untouched(self):
        active = AgentRun.objects.create(
            task=self.parent, stage=Task.Stage.DRAFT, status=AgentRun.Status.RUNNING,
            task_version=self.parent.version, request_snapshot="Work",
        )
        pending = AgentRun.objects.create(
            task=self.child, stage=Task.Stage.TESTING, status=AgentRun.Status.PENDING,
            task_version=self.child.version, request_snapshot="Work", initial_prompt="Prompt",
        )
        self.assertEqual(self.set_pause(self.parent, True).status_code, 302)
        self.assertIsNone(claim_next_run())
        continue_automatic_task(self.parent.pk)
        active.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(active.status, AgentRun.Status.RUNNING)
        self.assertFalse(active.cancel_requested)
        self.assertEqual(pending.status, AgentRun.Status.PENDING)
        self.assertFalse(pending.cancel_requested)
        with self.assertRaisesMessage(AcpUnavailable, "Resume the paused workflow"):
            create_run(self.child, stage=self.child.stage, task_version=self.child.version)

    def test_queued_epic_testing_is_not_cancelled_while_paused(self):
        self.parent.stage = Task.Stage.TESTING
        self.parent.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.parent.save()
        run = AgentRun.objects.create(
            task=self.parent, stage=Task.Stage.TESTING, status=AgentRun.Status.PENDING,
            task_version=self.parent.version, request_snapshot="Work", initial_prompt="Prompt",
        )
        self.set_pause(self.parent, True)
        self.assertIsNone(claim_next_run())
        continue_automatic_task(self.parent.pk)
        run.refresh_from_db()
        self.parent.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.PENDING)
        self.assertEqual(self.parent.stage, Task.Stage.TESTING)

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_queued_run_dispatches_after_resume(self, wake, discovery):
        endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="test-manual-pause")
        register_test_presence(endpoint)
        task = Task.objects.create(
            title="Queued", request="Work", plan="Plan",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        run = create_run(
            task, stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
            request_snapshot="Work", plan_snapshot="Plan",
        )
        self.set_pause(task, True)
        self.assertIsNone(claim_next_run())
        with self.captureOnCommitCallbacks(execute=True):
            self.set_pause(task, False)
        self.assertEqual(claim_next_run().pk, run.pk)
        wake.assert_called()

    def test_questions_remain_answerable_and_manual_pause_remains(self):
        run = AgentRun.objects.create(
            task=self.child, stage=self.child.stage, status=AgentRun.Status.RUNNING,
            task_version=self.child.version, request_snapshot="Work",
        )
        question_id = create_question(run.pk, "Which option?", TEXT_SCHEMA, "turn")
        self.set_pause(self.parent, True)
        answer_question(question_id, {"answer": "Option A"})
        self.child.refresh_from_db()
        run.refresh_from_db()
        self.assertTrue(self.child.manual_paused)
        self.assertEqual(self.child.automatic_pause_reason, "")
        self.assertEqual(run.status, AgentRun.Status.RUNNING)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_completed_run_advances_only_after_resume(self, wake):
        AcpEndpoint.objects.create(name="Worker", worker_id="test-manual-pause")
        task = Task.objects.create(
            title="Implementation", request="Work", plan="Plan",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED, brave_mode=True,
        )
        run = AgentRun.objects.create(
            task=task, stage=task.stage, status=AgentRun.Status.RUNNING, brave_mode=True,
            task_version=task.version, work_cycle=task.work_cycle, request_snapshot="Work",
        )
        self.set_pause(task, True)
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(
            run=run, kind="message",
            content="FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE",
        )
        continue_automatic_run(run.pk)
        task.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(task.stage, Task.Stage.DEVELOPER)
        self.assertIsNone(run.automation_processed_at)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.set_pause(task, False).status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.stage, Task.Stage.TESTING)
        next_run = task.runs.first()
        self.assertEqual(next_run.stage, Task.Stage.TESTING)
        self.assertTrue(next_run.brave_mode)
        wake.assert_called()

    def test_pause_rejects_stale_requests_and_requires_csrf(self):
        url = reverse("set_workflow_pause", args=[self.parent.pk])
        values = {"version": self.parent.version, "stage_version": self.parent.stage_version, "paused": "1"}
        self.assertEqual(Client(enforce_csrf_checks=True).post(url, values).status_code, 403)
        self.assertEqual(self.client.post(url, values).status_code, 302)
        self.assertEqual(self.client.post(url, values).status_code, 409)
        self.assertEqual(self.client.get(url).status_code, 405)
