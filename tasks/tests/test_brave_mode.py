import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from asgiref.sync import async_to_sync, sync_to_async
from django.db import OperationalError, close_old_connections, connection, transaction
from django.db.models import QuerySet
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from unittest.mock import AsyncMock, Mock, patch

from ..agent import RunClient, auto_approve_brave_operation
from ..models import AcpEndpoint, AgentRun, PermissionRequest, RepositorySettings, RunEvent, Task


class BraveModeTests(TestCase):
    def setUp(self):
        self.parent = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        self.child = Task.objects.create(title="Child", request="r", parent=self.parent)
        self.grandchild = Task.objects.create(title="Grandchild", request="r", parent=self.child)
        self.other = Task.objects.create(title="Other", request="r")
        self.url = reverse("set_brave_mode", args=[self.parent.pk])
        self.enable = {"enabled": "true", "previous": "false", "confirmed": "true"}

    def test_confirmed_toggle_propagates_both_values_and_new_children_inherit(self):
        self.assertRedirects(self.client.post(self.url, self.enable),
                             reverse("task_detail", args=[self.parent.pk]) + "#settings")
        for task in (self.parent, self.child, self.grandchild):
            task.refresh_from_db()
            self.assertTrue(task.brave_mode)
        self.other.refresh_from_db()
        self.assertFalse(self.other.brave_mode)
        new_child = Task.objects.create(title="New child", request="r", parent=self.parent)
        self.assertTrue(new_child.brave_mode)
        self.assertRedirects(self.client.post(reverse("set_brave_mode", args=[self.child.pk]), {
            "enabled": "false", "previous": "true",
        }), reverse("task_detail", args=[self.child.pk]) + "#settings")
        self.parent.refresh_from_db()
        self.assertTrue(self.parent.brave_mode)
        self.grandchild.refresh_from_db()
        self.assertFalse(self.grandchild.brave_mode)
        self.assertEqual(self.client.post(self.url, {"enabled": "false", "previous": "true"}).status_code, 302)
        self.assertFalse(Task.objects.filter(brave_mode=True).exists())
        self.parent.refresh_from_db()
        self.assertEqual((self.parent.version, self.parent.stage_version), (0, 0))

    def test_toggle_requires_post_csrf_confirmation_and_current_value(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, self.enable).status_code, 403)
        for data in ({}, {"enabled": "yes", "previous": "false"}, {
            "enabled": "true", "previous": "false",
        }):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertFalse(Task.objects.filter(brave_mode=True).exists())
        self.assertEqual(self.client.post(self.url, self.enable).status_code, 302)
        self.assertEqual(self.client.post(self.url, self.enable).status_code, 409)

    def test_settings_tab_shows_toggle_confirmation_and_enabled_indicator(self):
        page = self.client.get(reverse("task_detail", args=[self.parent.pk]))
        self.assertContains(page, 'data-task-tab="settings"')
        self.assertContains(page, "<h2>Brave Mode</h2>", html=True)
        self.assertContains(page, 'aria-checked="false"')
        self.assertContains(page, "data-brave-mode-dialog")
        self.assertNotContains(page, "Brave Mode on")
        self.client.post(self.url, self.enable)
        page = self.client.get(reverse("task_detail", args=[self.child.pk]))
        self.assertContains(page, 'aria-checked="true"')
        self.assertContains(page, "Brave Mode on")

    def test_database_busy_reports_failure_and_rolls_back_all_changes(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite-specific busy handling")
        original_update = QuerySet.update

        def busy_after_update(queryset, **kwargs):
            result = original_update(queryset, **kwargs)
            if queryset.model is Task and "updated_at" in kwargs:
                cause = sqlite3.OperationalError("database is locked")
                cause.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("database is locked") from cause
            return result

        with patch.object(QuerySet, "update", busy_after_update), self.assertLogs("tasks.views.settings", level="WARNING"):
            response = self.client.post(self.url, self.enable)
        self.assertContains(response, "Brave Mode was not changed", status_code=503)
        self.assertFalse(Task.objects.filter(brave_mode=True).exists())

    def test_unrelated_database_errors_are_not_reported_as_busy(self):
        cause = sqlite3.OperationalError("disk I/O error")
        cause.sqlite_errorcode = sqlite3.SQLITE_IOERR
        error = OperationalError("disk I/O error")
        error.__cause__ = cause
        with patch.object(QuerySet, "update", side_effect=error), self.assertRaises(OperationalError):
            self.client.post(self.url, self.enable)


class BraveModePersistenceTests(TransactionTestCase):
    def test_toggle_is_committed_and_survives_reopening_the_database(self):
        parent = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="r", parent=parent)
        url = reverse("set_brave_mode", args=[parent.pk])

        for enabled, previous in (("true", "false"), ("false", "true")):
            with self.subTest(enabled=enabled):
                response = Client().post(url, {
                    "enabled": enabled, "previous": previous, "confirmed": "true",
                })
                self.assertEqual(response.status_code, 302)
                self.assertFalse(connection.in_atomic_block)
                connection.close()

                for task_id in (parent.pk, child.pk):
                    self.assertEqual(Task.objects.get(pk=task_id).brave_mode, enabled == "true")
                    page = Client().get(reverse("task_detail", args=[task_id]))
                    self.assertContains(page, f'aria-checked="{enabled}"')

    def test_toggle_waits_for_concurrent_sqlite_writer(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite-specific lock-upgrade race")
        parent = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="r", parent=parent)
        attempting_update = Event()
        original_update = QuerySet.update

        def observed_update(queryset, **kwargs):
            if queryset.model is Task and "brave_mode" in kwargs:
                attempting_update.set()
            return original_update(queryset, **kwargs)

        def toggle():
            try:
                return Client().post(reverse("set_brave_mode", args=[parent.pk]), {
                    "enabled": "true", "previous": "false", "confirmed": "true",
                }).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                Task.objects.filter(pk=child.pk).update(priority=child.priority)
                with patch.object(QuerySet, "update", observed_update):
                    future = executor.submit(toggle)
                    self.assertTrue(attempting_update.wait(5), "Request did not reach the update")
                    with self.assertRaises(TimeoutError):
                        future.result(timeout=0.2)
            self.assertEqual(future.result(timeout=5), 302)
        parent.refresh_from_db()
        child.refresh_from_db()
        self.assertTrue(parent.brave_mode)
        self.assertTrue(child.brave_mode)


class BravePermissionTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title="Task", request="r", brave_mode=True)
        self.endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="brave-test")
        self.run = AgentRun.objects.create(
            task=self.task, acp_endpoint=self.endpoint, status=AgentRun.Status.RUNNING,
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
        permission = self.run.permissions.get()
        self.assertTrue(permission.resolved)
        decision = json.loads(self.run.events.get(kind="permission decision").content)
        self.assertEqual(decision["origin"], "task_brave_mode")
        self.assertTrue(decision["automatic"])
        self.assertEqual(RepositorySettings.objects.values().get(pk=1), before)
        self.task.refresh_from_db()
        self.assertEqual(self.task.approval_state, Task.ApprovalState.DRAFT)

    def test_disabled_cancelled_terminal_and_project_runs_do_not_auto_allow(self):
        approve = async_to_sync(auto_approve_brave_operation)
        Task.objects.filter(pk=self.task.pk).update(brave_mode=False)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        Task.objects.filter(pk=self.task.pk).update(brave_mode=True)
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=True)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False, status=AgentRun.Status.INTERRUPTED)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        project = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0, status=AgentRun.Status.RUNNING)
        self.assertIsNone(approve(project.pk, self.call, [self.option], self.option))
        self.assertFalse(PermissionRequest.objects.exists())

    def test_enabling_while_waiting_approves_the_existing_prompt(self):
        Task.objects.filter(pk=self.task.pk).update(brave_mode=False)
        tool = Mock(tool_call_id="call")
        tool.model_dump.return_value = self.call
        option = Mock(kind="allow_once")
        option.model_dump.return_value = self.option

        async def enable(_delay):
            await sync_to_async(Task.objects.filter(pk=self.task.pk).update)(brave_mode=True)

        with patch("tasks.agent.asyncio.sleep", side_effect=enable):
            response = async_to_sync(RunClient(self.run.pk).request_permission)("session", tool, [option])
        self.assertEqual(response.outcome.option_id, "allow")
        self.assertEqual(self.run.permissions.count(), 1)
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
        permission.refresh_from_db()
        self.assertEqual(permission.selected_option, "deny")
        self.assertEqual(approve(self.run.pk, self.call, [self.option], self.option), "allow")
        Task.objects.filter(pk=self.task.pk).update(brave_mode=False)
        self.assertIsNone(approve(self.run.pk, self.call, [self.option], self.option))
        self.assertEqual(self.run.events.filter(kind="permission decision").count(), 1)

    def test_permission_and_audit_are_atomic(self):
        with patch.object(RunEvent.objects, "create", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                async_to_sync(auto_approve_brave_operation)(self.run.pk, self.call, [self.option], self.option)
        self.assertFalse(self.run.permissions.exists())
