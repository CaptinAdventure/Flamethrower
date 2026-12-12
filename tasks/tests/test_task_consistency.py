from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from ..models import AcpEndpoint, Task


class TaskConsistencyTests(TestCase):
    def test_completion_and_reopening_have_one_authoritative_status(self):
        task = Task.objects.create(title="Work", request="r")
        task.status = Task.Status.DONE
        task.full_clean()
        self.assertEqual(task.stage, Task.Stage.FINISHED)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.DONE)
        task.refresh_from_db()
        self.assertTrue(task.finished)
        self.assertEqual(task.stage, Task.Stage.FINISHED)
        task.status, task.stage = Task.Status.READY, Task.Stage.TESTING
        task.save(update_fields=["status", "stage"])
        task.refresh_from_db()
        self.assertFalse(task.finished)
        task.status = Task.Status.DONE
        task.save(update_fields=["status"])
        task.refresh_from_db()
        self.assertEqual(task.stage, Task.Stage.FINISHED)
        with self.assertRaises(ValidationError):
            Task.objects.filter(pk=task.pk).update(stage=Task.Stage.FINISHED, status=Task.Status.READY)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.filter(pk=task.pk).update(stage=Task.Stage.DEVELOPER)
        task.refresh_from_db()
        self.assertEqual((task.status, task.stage), (Task.Status.DONE, Task.Stage.FINISHED))

    def test_acp_selection_is_derived_and_automatic_clears_the_endpoint(self):
        from ..forms import TaskAcpForm

        endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="consistency-worker")
        task = Task.objects.create(title="Work", request="r", selected_acp_endpoint=endpoint)
        self.assertEqual(task.acp_selection, Task.AcpSelection.EXPLICIT)
        form = TaskAcpForm({"acp_selection": "auto", "selected_acp_endpoint": endpoint.pk}, instance=task)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        task.refresh_from_db()
        self.assertEqual((task.acp_selection, task.selected_acp_endpoint_id), (Task.AcpSelection.AUTO, None))
        with self.assertRaises(AttributeError):
            task.finished = True
        with self.assertRaises(AttributeError):
            task.acp_selection = Task.AcpSelection.EXPLICIT


class TaskConsistencyMigrationTests(TransactionTestCase):
    def test_retiring_epic_testing_preserves_running_work_and_history(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [("tasks", "0031_task_consistency")]
        try:
            executor.migrate(previous)
            apps = executor.loader.project_state(previous).apps
            old_task = apps.get_model("tasks", "Task")
            old_run = apps.get_model("tasks", "AgentRun")
            old_event = apps.get_model("tasks", "RunEvent")
            old_gate = apps.get_model("tasks", "GateDecision")
            epic = old_task.objects.create(
                title="Waiting Epic", request="r", kind="epic", stage="testing",
                approval_state="plan_approved", automatic_pause_reason="Inspect historical findings",
            )
            queued = old_run.objects.create(task=epic, stage="testing", task_version=0, status="pending")
            completed = old_run.objects.create(task=epic, stage="testing", task_version=0, status="completed")
            old_event.objects.create(run=completed, kind="message", content="Historical testing report")
            gate = old_gate.objects.create(
                task=epic, stage="testing", task_version=0, result="failed", evidence="Historical finding",
            )
            protected = []
            for status in ("running", "interrupted"):
                task = old_task.objects.create(title=status, request="r", kind="epic", stage="testing")
                run = old_run.objects.create(task=task, stage="testing", task_version=0, status=status)
                protected.append((task.pk, run.pk, status))
            child = old_task.objects.create(title="Child task", request="r", stage="testing")
            MigrationExecutor(connection).migrate(latest)
            epic = Task.objects.get(pk=epic.pk)
            self.assertEqual((epic.stage, epic.automatic_pause_reason), (
                "review", "Inspect historical findings",
            ))
            from ..models import AgentRun, GateDecision

            queued = AgentRun.objects.get(pk=queued.pk)
            self.assertEqual(queued.status, AgentRun.Status.CANCELLED)
            self.assertIsNotNone(queued.finished_at)
            self.assertTrue(queued.events.filter(kind="status").exists())
            self.assertTrue(AgentRun.objects.get(pk=completed.pk).events.filter(
                content="Historical testing report",
            ).exists())
            self.assertEqual(GateDecision.objects.get(pk=gate.pk).evidence, "Historical finding")
            for task_id, run_id, status in protected:
                self.assertEqual(Task.objects.get(pk=task_id).stage, "testing")
                self.assertEqual(AgentRun.objects.get(pk=run_id).status, status)
            self.assertEqual(Task.objects.get(pk=child.pk).stage, "testing")
        finally:
            MigrationExecutor(connection).migrate(latest)

    def test_legacy_completion_and_routing_survive_forward_and_reverse_migration(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [("tasks", "0030_task_model_selection")]
        try:
            executor.migrate(previous)
            apps = executor.loader.project_state(previous).apps
            old_task = apps.get_model("tasks", "Task")
            endpoint = apps.get_model("tasks", "AcpEndpoint").objects.create(
                name="Worker", worker_id="legacy-consistency-worker",
            )
            flag_only = old_task.objects.create(title="Flag", request="r", finished=True)
            stage_only = old_task.objects.create(title="Stage", request="r", stage="finished")
            status_only = old_task.objects.create(title="Status", request="r", status="done")
            blocked = old_task.objects.create(
                title="Blocked", request="r", status="blocked", blocked_reason="Inspect work",
                stage="finished", finished=True, state="plan_approved",
            )
            pinned = old_task.objects.create(
                title="Pinned", request="r", acp_selection="explicit", selected_acp_endpoint=endpoint,
                state="scope_approved", version=7, stage_version=9, work_cycle=3,
            )
            executor = MigrationExecutor(connection)
            executor.migrate(latest)
            for old in (flag_only, stage_only, status_only):
                current = Task.objects.get(pk=old.pk)
                self.assertEqual((current.status, current.stage, current.finished), ("done", "finished", True))
            current = Task.objects.get(pk=blocked.pk)
            self.assertEqual((current.status, current.stage, current.finished), ("blocked", "testing", False))
            self.assertEqual(current.blocked_reason, "Inspect work")
            self.assertTrue(current.automatic_pause_reason)
            current = Task.objects.get(pk=pinned.pk)
            self.assertEqual(
                (current.approval_state, current.version, current.stage_version, current.work_cycle),
                ("scope_approved", 7, 9, 3),
            )
            self.assertEqual((current.acp_selection, current.selected_acp_endpoint_id), ("explicit", endpoint.pk))
            executor = MigrationExecutor(connection)
            executor.migrate(previous)
            restored = old_task.objects.get(pk=pinned.pk)
            self.assertEqual((restored.state, restored.acp_selection), ("scope_approved", "explicit"))
            self.assertTrue(old_task.objects.get(pk=flag_only.pk).finished)
        finally:
            MigrationExecutor(connection).migrate(latest)
