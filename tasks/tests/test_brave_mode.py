import json
import re
import sqlite3
from asgiref.sync import async_to_sync, sync_to_async
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from django.db import OperationalError, close_old_connections, connection, transaction
from django.db.models import QuerySet
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from threading import Event
from unittest.mock import AsyncMock, Mock, patch

from ..acp import create_run
from ..agent import RunClient, auto_approve_brave_operation
from ..automation import continue_automatic_run, continue_automatic_task
from ..models import AcpEndpoint, AgentRun, PermissionRequest, RepositorySettings, RunEvent, Task


class BraveModeTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title="Task", request="r")
        self.run = AgentRun.objects.create(task=self.task, task_version=0, status=AgentRun.Status.RUNNING)
        self.other = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0, status=AgentRun.Status.RUNNING)
        self.url = reverse("set_task_brave_mode", args=[self.task.pk])
        self.enable = {"enabled": "true", "previous": "false", "confirmed": "true"}

    def test_confirmed_toggle_only_changes_selected_run(self):
        self.assertRedirects(self.client.post(self.url, self.enable),
                             reverse("task_detail", args=[self.task.pk]) + "#settings")
        self.run.refresh_from_db()
        self.other.refresh_from_db()
        self.assertTrue(self.run.brave_mode)
        self.assertFalse(self.other.brave_mode)
        self.assertTrue(self.run.events.filter(kind="human brave mode", content__contains="enabled").exists())
        self.assertEqual(self.client.post(self.url, {"enabled": "false", "previous": "true"}).status_code, 302)
        self.run.refresh_from_db()
        self.assertFalse(self.run.brave_mode)
        self.assertTrue(self.run.events.filter(kind="human brave mode", content__contains="disabled").exists())

    def test_project_run_can_be_toggled(self):
        url = reverse("set_brave_mode", args=[self.other.pk])
        self.assertRedirects(self.client.post(url, self.enable), reverse("project_run_detail", args=[self.other.pk]))
        self.other.refresh_from_db()
        self.assertTrue(self.other.brave_mode)
        self.run.refresh_from_db()
        self.assertFalse(self.run.brave_mode)

    def test_epic_toggle_updates_run_and_child_inheritance_setting(self):
        epic = Task.objects.create(kind=Task.Kind.EPIC, title="Epic", request="r")
        epic_run = AgentRun.objects.create(task=epic, task_version=0, status=AgentRun.Status.RUNNING)
        url = reverse("set_task_brave_mode", args=[epic.pk])

        self.assertRedirects(self.client.post(url, self.enable), reverse("task_detail", args=[epic.pk]) + "#settings")
        epic.refresh_from_db()
        epic_run.refresh_from_db()
        self.assertTrue(epic_run.brave_mode)
        self.assertTrue(epic.brave_mode)

        self.assertEqual(self.client.post(url, {"enabled": "false", "previous": "true"}).status_code, 302)
        epic.refresh_from_db()
        epic_run.refresh_from_db()
        self.assertFalse(epic_run.brave_mode)
        self.assertFalse(epic.brave_mode)

    def test_epic_toggle_rolls_back_run_and_inheritance_setting_together(self):
        epic = Task.objects.create(kind=Task.Kind.EPIC, title="Epic", request="r")
        epic_run = AgentRun.objects.create(task=epic, task_version=0, status=AgentRun.Status.RUNNING)
        with patch.object(RunEvent.objects, "bulk_create", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                self.client.post(reverse("set_task_brave_mode", args=[epic.pk]), self.enable)
        epic.refresh_from_db()
        epic_run.refresh_from_db()
        self.assertFalse(epic_run.brave_mode)
        self.assertFalse(epic.brave_mode)

    def test_toggle_requires_post_csrf_confirmation_and_current_value(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, self.enable).status_code, 403)
        for data in ({}, {"enabled": "yes", "previous": "false"}, {"enabled": "true", "previous": "false"}):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertEqual(self.client.post(self.url, self.enable).status_code, 302)
        self.assertEqual(self.client.post(self.url, self.enable).status_code, 409)

    def test_old_run_form_cannot_enable_expanded_task_scope(self):
        response = self.client.post(reverse("set_brave_mode", args=[self.run.pk]), self.enable)
        self.assertContains(response, "Reload the task", status_code=409)
        self.run.refresh_from_db()
        self.task.refresh_from_db()
        self.assertFalse(self.run.brave_mode)
        self.assertFalse(self.task.brave_mode)

    def test_task_and_project_pages_show_run_controls(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, 'aria-checked="false"')
        self.assertContains(page, "data-brave-mode-dialog")
        self.assertNotContains(page, "Brave Mode on")
        self.client.post(self.url, self.enable)
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, 'aria-checked="true"')
        self.assertContains(page, "Brave Mode on")
        page = self.client.get(reverse("project_run_detail", args=[self.other.pk]))
        self.assertContains(page, reverse("set_brave_mode", args=[self.other.pk]))
        self.assertContains(page, "brave-mode.js")

    def test_epic_confirmation_discloses_child_scope_and_destructive_operations(self):
        epic = Task.objects.create(kind=Task.Kind.EPIC, title="Epic", request="r")
        AgentRun.objects.create(task=epic, task_version=0, status=AgentRun.Status.RUNNING)
        page = self.client.get(reverse("task_detail", args=[epic.pk]))
        self.assertContains(page, "Applies immediately to active runs and to future runs")
        self.assertContains(page, "This immediately affects active runs and future runs for this task and all descendants")
        self.assertContains(page, "destructive operations")
        self.assertContains(page, "New child tasks inherit this setting")

    def test_rendered_controls_submit_with_csrf_protection(self):
        client = Client(enforce_csrf_checks=True)
        for page_url, toggle_url, run in (
                (reverse("task_detail", args=[self.task.pk]), reverse("set_task_brave_mode", args=[self.task.pk]), self.run),
                (reverse("project_run_detail", args=[self.other.pk]), reverse("set_brave_mode", args=[self.other.pk]), self.other),
        ):
            with self.subTest(run=run.pk):
                page = client.get(page_url)
                form = re.search(r'<form\b[^>]*data-brave-mode-form[^>]*>(.*?)</form>',
                                 page.content.decode(), re.DOTALL)
                self.assertIsNotNone(form)
                token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', form.group(1))
                self.assertIsNotNone(token)
                response = client.post(toggle_url, {
                    **self.enable, "csrfmiddlewaretoken": token.group(1),
                })
                self.assertEqual(response.status_code, 302)
                run.refresh_from_db()
                self.assertTrue(run.brave_mode)

    def test_idle_task_toggle_propagates_to_descendants_and_active_runs(self):
        root = Task.objects.create(kind=Task.Kind.EPIC, title="Root", request="r")
        child = Task.objects.create(kind=Task.Kind.EPIC, parent=root, title="Child", request="r")
        grandchild = Task.objects.create(parent=child, title="Grandchild", request="r")
        active = AgentRun.objects.create(task=grandchild, task_version=0, status=AgentRun.Status.WAITING)
        historical = AgentRun.objects.create(task=child, task_version=0, status=AgentRun.Status.COMPLETED)
        url = reverse("set_task_brave_mode", args=[root.pk])

        page = self.client.get(reverse("task_detail", args=[root.pk]))
        self.assertContains(page, url)
        self.assertEqual(self.client.post(url, self.enable).status_code, 302)
        for task in (root, child, grandchild):
            task.refresh_from_db()
            self.assertTrue(task.brave_mode)
        active.refresh_from_db()
        historical.refresh_from_db()
        self.assertTrue(active.brave_mode)
        self.assertFalse(historical.brave_mode)
        self.assertTrue(active.events.filter(kind="human brave mode", content__contains="enabled").exists())
        new_child = Task.objects.create(parent=grandchild, title="New child", request="r")
        self.assertTrue(new_child.brave_mode)
        self.assertFalse(self.task.brave_mode)

        self.assertEqual(self.client.post(url, {"enabled": "false", "previous": "true"}).status_code, 302)
        for task in (root, child, grandchild, new_child):
            task.refresh_from_db()
            self.assertFalse(task.brave_mode)
        active.refresh_from_db()
        self.assertFalse(active.brave_mode)
        self.assertTrue(active.events.filter(kind="human brave mode", content__contains="disabled").exists())

    def test_idle_task_toggle_requires_confirmation_and_rejects_stale_value(self):
        url = reverse("set_task_brave_mode", args=[self.task.pk])
        self.assertEqual(self.client.post(url, {"enabled": "true", "previous": "false"}).status_code, 400)
        self.assertEqual(self.client.post(url, self.enable).status_code, 302)
        self.assertEqual(self.client.post(url, self.enable).status_code, 409)

    def test_new_independent_run_uses_task_setting(self):
        task = Task.objects.create(title="Idle", request="r")
        AcpEndpoint.objects.create(name="Worker", worker_id="brave-new-run")
        url = reverse("set_task_brave_mode", args=[task.pk])
        self.assertEqual(self.client.post(url, self.enable).status_code, 302)
        run = create_run(task, stage=Task.Stage.ARCHITECT, task_version=0, request_snapshot="r", plan_snapshot="")
        self.assertTrue(run.brave_mode)
        self.assertTrue(run.events.filter(kind="human brave mode").exists())

    def test_database_busy_reports_failure_and_rolls_back(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite-specific busy handling")
        original_update = QuerySet.update

        def busy_after_update(queryset, **kwargs):
            result = original_update(queryset, **kwargs)
            if queryset.model is AgentRun and "brave_mode" in kwargs:
                cause = sqlite3.OperationalError("database is locked")
                cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("database is locked") from cause
            return result

        with patch.object(QuerySet, "update", busy_after_update), self.assertLogs("tasks.views.settings", level="WARNING"):
            response = self.client.post(self.url, self.enable)
        self.assertContains(response, "Brave Mode was not changed", status_code=503)
        self.run.refresh_from_db()
        self.assertFalse(self.run.brave_mode)

    def test_unrelated_database_errors_are_not_reported_as_busy(self):
        cause = sqlite3.OperationalError("disk I/O error")
        cause.sqlite_errorcode = sqlite3.SQLITE_IOERR
        error = OperationalError("disk I/O error")
        error.__cause__ = cause
        with patch.object(QuerySet, "update", side_effect=error), self.assertRaises(OperationalError):
            self.client.post(self.url, self.enable)


class BraveModePersistenceTests(TransactionTestCase):
    def test_toggle_commits_and_waits_for_sqlite_writer(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite-specific lock-upgrade race")
        task = Task.objects.create(title="Task", request="r")
        run = AgentRun.objects.create(task=task, task_version=0, status=AgentRun.Status.RUNNING)
        attempting_update = Event()
        original_update = QuerySet.update

        def observed_update(queryset, **kwargs):
            if queryset.model is Task and "brave_mode" in kwargs:
                attempting_update.set()
            return original_update(queryset, **kwargs)

        def toggle():
            try:
                return Client().post(reverse("set_task_brave_mode", args=[task.pk]), {
                    "enabled": "true", "previous": "false", "confirmed": "true",
                }).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Task.objects.filter(pk=task.pk).update(priority=task.priority)
                with patch.object(QuerySet, "update", observed_update):
                    future = executor.submit(toggle)
                    self.assertTrue(attempting_update.wait(5))
                    with self.assertRaises(TimeoutError):
                        future.result(timeout=0.2)
            self.assertEqual(future.result(timeout=5), 302)
        connection.close()
        self.assertTrue(AgentRun.objects.get(pk=run.pk).brave_mode)


class BravePermissionTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title="Task", request="r")
        self.run = AgentRun.objects.create(
            task=self.task, status=AgentRun.Status.RUNNING, brave_mode=True,
            task_version=0, request_snapshot="r", plan_snapshot="p",
        )
        self.option = {"optionId": "allow", "kind": "allow_once"}
        self.call = {"kind": "delete", "title": "Potentially sensitive operation"}

    def test_unrestricted_permissions_are_approved_and_audited_without_saving_rules(self):
        tool = Mock(tool_call_id="call")
        tool.model_dump.return_value = self.call
        option = Mock(kind="allow_once")
        option.model_dump.return_value = self.option
        before = RepositorySettings.objects.values().get(pk=1)
        with patch("tasks.agent.permission_judge_enabled", new_callable=AsyncMock) as judge:
            response = async_to_sync(RunClient(self.run.pk).request_permission)("session", tool, [option])
        self.assertEqual(response.outcome.option_id, "allow")
        judge.assert_not_awaited()
        self.assertTrue(self.run.permissions.get().resolved)
        decision = json.loads(self.run.events.get(kind="permission decision").content)
        self.assertEqual(decision["origin"], "run_brave_mode")
        self.assertTrue(decision["automatic"])
        self.assertEqual(RepositorySettings.objects.values().get(pk=1), before)

    def test_project_runs_can_auto_allow_but_disabled_cancelled_and_terminal_runs_cannot(self):
        approve = async_to_sync(auto_approve_brave_operation)
        project = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0, status=AgentRun.Status.RUNNING, brave_mode=True)
        self.assertEqual(approve(project.pk, self.call, [self.option], self.option), "allow")
        decision = json.loads(project.events.get(kind="permission decision").content)
        self.assertEqual(decision["origin"], "run_brave_mode")
        AgentRun.objects.filter(pk=self.run.pk).update(brave_mode=False)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        AgentRun.objects.filter(pk=self.run.pk).update(brave_mode=True, cancel_requested=True)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False, status=AgentRun.Status.INTERRUPTED)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        self.assertFalse(self.run.permissions.exists())

    def test_enabling_while_waiting_approves_the_existing_prompt(self):
        AgentRun.objects.filter(pk=self.run.pk).update(brave_mode=False)
        tool = Mock(tool_call_id="call")
        tool.model_dump.return_value = self.call
        option = Mock(kind="allow_once")
        option.model_dump.return_value = self.option

        async def enable(_delay):
            await sync_to_async(AgentRun.objects.filter(pk=self.run.pk).update)(brave_mode=True)

        with patch("tasks.agent.asyncio.sleep", side_effect=enable):
            response = async_to_sync(RunClient(self.run.pk).request_permission)("session", tool, [option])
        self.assertEqual(response.outcome.option_id, "allow")
        self.assertTrue(self.run.permissions.get().resolved)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)
        self.task.refresh_from_db()
        self.assertEqual(self.task.automatic_pause_reason, "")

    def test_manual_denial_is_not_overwritten_and_disabling_restores_normal_policy(self):
        permission = PermissionRequest.objects.create(
            run=self.run, tool_call=self.call, options=[self.option], resolved=True, selected_option="deny",
        )
        approve = async_to_sync(auto_approve_brave_operation)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option, permission.pk))
        self.assertEqual(approve(self.run.pk, self.call, [self.option], self.option), "allow")
        AgentRun.objects.filter(pk=self.run.pk).update(brave_mode=False)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        permission.refresh_from_db()
        self.assertEqual(permission.selected_option, "deny")

    def test_permission_and_audit_are_atomic(self):
        with patch.object(RunEvent.objects, "create", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                async_to_sync(auto_approve_brave_operation)(self.run.pk, self.call, [self.option], self.option)
        self.assertFalse(self.run.permissions.exists())


class BraveContinuationTests(TestCase):
    def setUp(self):
        AcpEndpoint.objects.create(name="Worker", worker_id="brave-continuation")
        self.task = Task.objects.create(
            title="Task", request="r", plan="p", approval_state=Task.ApprovalState.PLAN_APPROVED,
            stage=Task.Stage.DEVELOPER, brave_mode=True,
        )
        self.run = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.DEVELOPER, task_version=0, status=AgentRun.Status.COMPLETED,
            request_snapshot="r", plan_snapshot="p", brave_mode=True,
        )
        RunEvent.objects.create(
            run=self.run, kind="message",
            content="Done.\nFLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE",
        )

    @patch("tasks.automation._launch")
    def test_direct_automatic_continuation_inherits_mode(self, launch):
        continue_automatic_run(self.run.pk)
        next_run = self.task.runs.first()
        self.assertEqual(next_run.stage, Task.Stage.TESTING)
        self.assertTrue(next_run.brave_mode)
        self.assertTrue(next_run.events.filter(kind="human brave mode").exists())
        launch.assert_called_once()

    @patch("tasks.automation._launch")
    def test_direct_continuation_uses_task_setting_not_previous_run_or_parent(self, launch):
        epic = Task.objects.create(
            kind=Task.Kind.EPIC, title="Epic", request="r", stage=Task.Stage.IMPLEMENTATION,
            approval_state=Task.ApprovalState.PLAN_APPROVED, brave_mode=True,
        )
        self.task.parent = epic
        self.task.brave_mode = False
        self.task.save(update_fields=["parent", "brave_mode"])

        continue_automatic_run(self.run.pk)

        self.assertFalse(self.task.runs.first().brave_mode)
        launch.assert_called_once()

    @patch("tasks.automation._launch")
    def test_independent_continuation_starts_with_mode_off(self, launch):
        Task.objects.filter(pk=self.task.pk).update(stage=Task.Stage.TESTING, brave_mode=False)
        continue_automatic_task(self.task.pk)
        self.assertFalse(self.task.runs.first().brave_mode)
        launch.assert_called_once()

    @patch("tasks.automation._launch")
    def test_automatic_rework_inherits_across_work_cycle(self, launch):
        Task.objects.filter(pk=self.task.pk).update(stage=Task.Stage.TESTING)
        self.run.stage = Task.Stage.TESTING
        self.run.save(update_fields=["stage"])
        self.run.events.all().delete()
        report = {
            "result": "failed", "recommendation": "rework", "summary": "Checks failed",
            "evidence": "A test failed", "untested": "Other checks", "reason": "Fix the failure",
        }
        RunEvent.objects.create(
            run=self.run, kind="message",
            content="FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(report) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION",
        )
        continue_automatic_run(self.run.pk)
        next_run = self.task.runs.first()
        self.assertEqual((next_run.stage, next_run.work_cycle), (Task.Stage.DEVELOPER, 1))
        self.assertTrue(next_run.brave_mode)
        launch.assert_called_once()
