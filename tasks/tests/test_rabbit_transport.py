import aio_pika
import asyncio
import json
import os
import sys
import uuid
from acp.interfaces import Client
from asgiref.sync import async_to_sync, sync_to_async
from datetime import datetime, timedelta, timezone
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.urls import reverse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase as UnitTestCase, skipUnless
from unittest.mock import patch

from flamethrower.api_routes import RESOURCES, operation_request
from flamethrower.rabbit_transport import WorkerCapacityUnavailable, connect_worker, open_worker, worker_queue
from flamethrower.rabbit_worker import RabbitWorker, run_worker
from ..forms import AcpEndpointForm
from ..models import AcpEndpoint, AgentRun, DeferredTask, LinkType, RepositorySettings, RunEvent, Task, TaskLink
from ..rabbit_gateway import READ_OPERATIONS, conversation_request


class WorkerOnlyMigrationTests(UnitTestCase):
    def test_capacity_migration_preserves_existing_limits_and_defaults_new_endpoints_to_five(self):
        alias = "capacity_migration"
        with TemporaryDirectory() as directory:
            connections.databases[alias] = {
                **connection.settings_dict, "NAME": str(Path(directory) / "migration.sqlite3"),
            }
            database = connections[alias]
            try:
                before = [("tasks", "0021_worker_command_prefixes")]
                executor = MigrationExecutor(database)
                executor.migrate(before)
                endpoints = executor.loader.project_state(before).apps.get_model("tasks", "AcpEndpoint").objects.using(alias)
                old = endpoints.create(name="Existing", worker_id="existing", session_limit=1)
                after = [("tasks", "0023_agentrun_dispatch_after_agentrun_worker_instance_id")]
                executor = MigrationExecutor(database)
                executor.migrate(after)
                endpoints = executor.loader.project_state(after).apps.get_model("tasks", "AcpEndpoint").objects.using(alias)
                self.assertEqual(endpoints.get(pk=old.pk).session_limit, 1)
                self.assertEqual(endpoints.create(name="New", worker_id="new").session_limit, 5)
            finally:
                database.close()
                del connections[alias]
                del connections.databases[alias]

    def test_upgrade_retires_direct_endpoints_without_rewriting_run_history(self):
        alias = "worker_migration"
        with TemporaryDirectory() as directory:
            connections.databases[alias] = {
                **connection.settings_dict, "NAME": str(Path(directory) / "migration.sqlite3"),
            }
            database = connections[alias]
            try:
                before = [("tasks", "0009_rabbitmq_endpoints")]
                executor = MigrationExecutor(database)
                executor.migrate(before)
                old = executor.loader.project_state(before).apps
                endpoints = old.get_model("tasks", "AcpEndpoint").objects.using(alias)
                runs = old.get_model("tasks", "AgentRun").objects.using(alias)
                direct = endpoints.create(name="Old", host="127.0.0.1", port=4312, session_limit=5)
                worker = endpoints.create(
                    name="Mac", transport="rabbitmq", worker_id=f"retired-endpoint-{direct.pk}", port=1,
                    session_limit=1,
                )
                run = runs.create(
                    stage="project", task_version=0, acp_endpoint=direct, request_snapshot="Original request",
                    plan_snapshot="", status="completed", session_id="original-session",
                )
                recorded = runs.create(
                    stage="project", task_version=0, acp_endpoint=direct, request_snapshot="Older request",
                    plan_snapshot="", status="completed", acp_host="localhost", acp_port=3000,
                )
                after = [("tasks", "0010_worker_only")]
                executor = MigrationExecutor(database)
                executor.migrate(after)
                current = executor.loader.project_state(after).apps
                retired = current.get_model("tasks", "AcpEndpoint").objects.using(alias).get(pk=direct.pk)
                self.assertFalse(retired.enabled)
                self.assertIn("127.0.0.1:4312", retired.last_error)
                self.assertNotEqual(retired.worker_id, worker.worker_id)
                self.assertEqual(retired.session_limit, 1)
                current_worker = current.get_model("tasks", "AcpEndpoint").objects.using(alias).get(pk=worker.pk)
                self.assertEqual(current_worker.worker_id, worker.worker_id)
                self.assertTrue(current_worker.enabled)
                current_runs = current.get_model("tasks", "AgentRun").objects.using(alias)
                history = current_runs.get(pk=run.pk)
                self.assertEqual((history.acp_host, history.acp_port), ("127.0.0.1", 4312))
                self.assertEqual((history.request_snapshot, history.status, history.session_id),
                                 ("Original request", "completed", "original-session"))
                history = current_runs.get(pk=recorded.pk)
                self.assertEqual((history.acp_host, history.acp_port), ("localhost", 3000))
            finally:
                database.close()
                del connections[alias]
                del connections.databases[alias]


class RabbitEndpointTests(TestCase):
    def test_worker_form_accepts_no_tcp_address_and_rejects_duplicate_or_invalid_workers(self):
        data = {
            "name": "Mac", "worker_id": "demo.mac",
            "session_limit": 1, "priority": 1, "enabled": "on",
        }
        form = AcpEndpointForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        endpoint = form.save()
        self.assertEqual(endpoint.address, "RabbitMQ worker demo.mac")
        for changes, field in (
                ({"name": "Duplicate"}, "worker_id"),
                ({"worker_id": "bad/id"}, "worker_id"),
                ({"worker_id": "other", "session_limit": 0}, "session_limit"),
        ):
            with self.subTest(changes=changes):
                invalid = AcpEndpointForm({**data, **changes})
                self.assertFalse(invalid.is_valid())
                self.assertIn(field, invalid.errors)

    def test_broker_run_never_auto_approves_host_filesystem_permissions(self):
        from asgiref.sync import async_to_sync
        from ..agent import auto_approve_safe_operation

        endpoint = AcpEndpoint.objects.create(name="Mac", worker_id="mac", session_limit=1)
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        RepositorySettings.objects.filter(pk=1).update(allowed_command_prefixes=["python"])
        result = async_to_sync(auto_approve_safe_operation)(
            run.pk, {"kind": "execute", "rawInput": {"command": "python example.py"}},
            [], {"optionId": "allow", "kind": "allow_once"},
        )
        self.assertIsNone(result)
        self.assertFalse(run.permissions.exists())

    def test_worker_uses_removable_mcp_rules_with_kind_mismatch_scope(self):
        from asgiref.sync import async_to_sync
        from ..agent import auto_approve_safe_operation
        endpoint = AcpEndpoint.objects.create(name="Mac", worker_id="mac", session_limit=1)
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        rule = {"server": "flamethrower", "tool": None}
        clion_rule = {
            "server": "CLion", "tool": None,
            "kindMismatch": {"origin": "read", "permission": "other"},
        }
        RepositorySettings.objects.filter(pk=1).update(allowed_mcp_tools=[rule, clion_rule])
        approve = async_to_sync(auto_approve_safe_operation)
        option = {"optionId": "allow", "kind": "allow_once"}

        def call(server, tool, origin_kind="other"):
            return {
                "kind": "other", "title": tool, "rawInput": {"x": 1},
                "originToolCall": {"kind": origin_kind, "title": f"{server}-{tool}", "rawInput": {"x": 1}},
            }

        for tool in ("get_task", "update_task"):
            self.assertEqual(approve(run.pk, call("flamethrower", tool), [option], option), "allow")
        decision = json.loads(run.events.filter(kind="permission decision").first().content)
        self.assertEqual(decision["origin"], "repository_mcp_policy")
        self.assertEqual(decision["allowedMcpRule"], rule)
        for tool in ("read_file", "list_directory_tree"):
            self.assertEqual(approve(run.pk, call("CLion", tool, "read"), [option], option), "allow")
        decision = json.loads(run.events.filter(kind="permission decision").last().content)
        self.assertEqual(decision["allowedMcpRule"], clion_rule)
        self.assertIsNone(approve(run.pk, call("CLion", "read_file"), [option], option))
        self.assertIsNone(approve(run.pk, call("Other", "get_task", "read"), [option], option))
        self.assertIsNone(approve(run.pk, call("flamethrower-other", "get_task"), [option], option))
        self.assertIsNone(approve(run.pk, call("flamethrower", "get_task", "read"), [option], option))
        invalid = call("flamethrower", "get_task")
        invalid["rawInput"] = {"x": 2}
        self.assertIsNone(approve(run.pk, invalid, [option], option))
        self.assertEqual(self.client.post(reverse("remove_mcp_rule"), {
            "scope": "server", "server": "flamethrower",
        }).status_code, 302)
        self.assertIsNone(approve(run.pk, call("flamethrower", "get_task"), [option], option))
        self.assertEqual(self.client.post(reverse("remove_mcp_rule"), {
            "scope": "server", "server": "CLion", "kind_mismatch": "read:other",
        }).status_code, 302)
        self.assertIsNone(approve(run.pk, call("CLion", "read_file", "read"), [option], option))

    def test_worker_identity_cannot_change_while_a_run_is_reserved(self):
        endpoint = AcpEndpoint.objects.create(
            name="Mac", worker_id="mac", session_limit=1,
        )
        task = Task.objects.create(title="Demo", request="Demo")
        AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.INTERRUPTED,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        form = AcpEndpointForm({
            "name": "Mac", "worker_id": "different",
            "session_limit": 1, "priority": 1, "enabled": "on",
        }, instance=endpoint)
        self.assertFalse(form.is_valid())
        self.assertIn("Resolve active", str(form.non_field_errors()))

    def test_interrupted_worker_is_not_automatically_resumed(self):
        from ..agent_scheduler import claim_next_run, recover_interrupted_runs

        endpoint = AcpEndpoint.objects.create(
            name="Mac", worker_id="mac", session_limit=1,
        )
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan", session_id="old-session",
        )
        recover_interrupted_runs()
        self.assertIsNone(claim_next_run())
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertEqual(run.session_id, "old-session")


class RabbitConversationTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Demo", request="Demo", stage=Task.Stage.DEVELOPER,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.run = AgentRun.objects.create(
            task=self.task, task_version=0, stage=self.task.stage,
            status=AgentRun.Status.RUNNING, request_snapshot="Demo", plan_snapshot="Plan",
        )

    def call(self, method, suffix, payload=None):
        return conversation_request(self.run.pk, {
            "method": method, "endpoint": f"/api/tasks/{self.task.pk}/{suffix}", "payload": payload,
        })

    def operation(self, name, **values):
        method, endpoint, payload = operation_request(name, values)
        return conversation_request(self.run.pk, {
            "method": method, "endpoint": endpoint, "payload": payload,
        })

    def project_operation(self, run, name, **values):
        method, endpoint, payload = operation_request(name, values)
        return conversation_request(run.pk, {
            "method": method, "endpoint": endpoint, "payload": payload,
        })

    def test_chat_can_update_existing_task_content_and_metadata_with_change_only_audit(self):
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        run = AgentRun.objects.create(
            stage=AgentRun.PROJECT, project_mode=AgentRun.ProjectMode.CHAT,
            task_version=0, status=AgentRun.Status.RUNNING, request_snapshot="Chat", plan_snapshot="",
        )
        status, content = self.project_operation(
            run, "update_task", task_id=self.task.pk, version=self.task.version,
            stage_version=self.task.stage_version, plan="Revised plan",
        )
        self.assertEqual(status, 200, content)
        self.assertEqual(content["state"], Task.ApprovalState.SCOPE_APPROVED)
        self.assertEqual(run.events.filter(kind="project task change").count(), 1)

        status, unchanged_content = self.project_operation(
            run, "update_task", task_id=self.task.pk, version=content["version"],
            stage_version=content["stage_version"], plan="Revised plan",
        )
        self.assertEqual(status, 200, unchanged_content)
        self.assertEqual(run.events.filter(kind="project task change").count(), 1)

        status, metadata = self.project_operation(
            run, "update_metadata", task_id=self.task.pk, version=content["version"],
            stage_version=content["stage_version"], status="blocked", blocked_reason="Waiting",
        )
        self.assertEqual(status, 200, metadata)
        self.assertEqual(metadata["status"], Task.Status.BLOCKED)
        self.assertEqual(run.events.filter(kind="project task change").count(), 2)

        status, unchanged = self.project_operation(
            run, "update_metadata", task_id=self.task.pk, version=metadata["version"],
            stage_version=metadata["stage_version"], status="blocked", blocked_reason="Waiting",
        )
        self.assertEqual(status, 200, unchanged)
        self.assertEqual(run.events.filter(kind="project task change").count(), 2)
        self.assertEqual(
            [json.loads(event.content)["operation"] for event in run.events.filter(
                kind="project task change",
            ).order_by("id")],
            ["update_task", "update_metadata"],
        )

    def test_chat_can_create_link_and_approve_work(self):
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        run = AgentRun.objects.create(
            stage=AgentRun.PROJECT, project_mode=AgentRun.ProjectMode.CHAT,
            task_version=0, status=AgentRun.Status.RUNNING, request_snapshot="Chat", plan_snapshot="",
        )
        status, created = self.project_operation(run, "create_task", title="New", request="Scope", plan="Plan")
        self.assertEqual(status, 201)
        status, link = self.project_operation(
            run, "link_task", task_id=created["id"], target_id=self.task.pk,
            link_type_id=LinkType.objects.get(name="Blocks").pk, direction="in",
        )
        self.assertEqual(status, 201, link)
        self.assertTrue(TaskLink.objects.filter(pk=link["id"]).exists())
        for operation in ("approve_request", "approve_plan"):
            status, created = self.project_operation(
                run, operation, task_id=created["id"], version=created["version"],
                stage_version=created["stage_version"],
            )
            self.assertEqual(status, 200, created)
        self.assertEqual(Task.objects.get(pk=created["id"]).approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(
            [json.loads(event.content)["operation"] for event in run.events.filter(kind="project task change").order_by("id")],
            ["create_task", "link_task", "approve_request", "approve_plan"],
        )

    def test_chat_can_approve_existing_work_with_fresh_revisions(self):
        run = AgentRun.objects.create(
            stage=AgentRun.PROJECT, project_mode=AgentRun.ProjectMode.CHAT,
            task_version=0, status=AgentRun.Status.RUNNING, request_snapshot="Chat", plan_snapshot="",
        )
        task = Task.objects.create(title="Existing draft", request="Scope", plan="Plan")
        status, result = self.project_operation(
            run, "approve_request", task_id=task.pk, version=task.version, stage_version=task.stage_version,
        )
        self.assertEqual(status, 200, result)
        status, result = self.project_operation(
            run, "approve_plan", task_id=task.pk, version=result["version"], stage_version=result["stage_version"],
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(run.events.filter(kind="project task change").count(), 2)

    def test_chat_task_updates_reject_stale_revisions_and_active_or_interrupted_runs(self):
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        run = AgentRun.objects.create(
            stage=AgentRun.PROJECT, project_mode=AgentRun.ProjectMode.CHAT,
            task_version=0, status=AgentRun.Status.RUNNING, request_snapshot="Chat", plan_snapshot="",
        )
        stale_status, _ = self.project_operation(
            run, "update_task", task_id=self.task.pk, version=self.task.version + 1,
            stage_version=self.task.stage_version, plan="Stale plan",
        )
        self.assertEqual(stale_status, 409)

        other_run = AgentRun.objects.create(
            task=self.task, task_version=self.task.version, status=AgentRun.Status.RUNNING,
            request_snapshot="Other", plan_snapshot="",
        )
        active_status, _ = self.project_operation(
            run, "update_task", task_id=self.task.pk, version=self.task.version,
            stage_version=self.task.stage_version, plan="Active plan",
        )
        self.assertEqual(active_status, 409)
        other_run.status = AgentRun.Status.INTERRUPTED
        other_run.save(update_fields=["status"])
        interrupted_status, _ = self.project_operation(
            run, "update_metadata", task_id=self.task.pk, version=self.task.version,
            stage_version=self.task.stage_version, status="blocked", blocked_reason="Waiting",
        )
        self.assertEqual(interrupted_status, 409)
        self.assertFalse(run.events.filter(kind="project task change").exists())

    def test_managed_run_can_add_prerequisite_and_cancel_itself(self):
        prerequisite = Task.objects.create(title="Prerequisite", request="r")
        blocks = LinkType.objects.get(name="Blocks")
        status, result = self.operation(
            "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
            link_type_id=blocks.pk, direction="in",
        )
        self.assertEqual(status, 201, result)
        self.assertTrue(TaskLink.objects.filter(source=prerequisite, target=self.task, link_type=blocks).exists())
        self.run.refresh_from_db()
        self.assertTrue(self.run.cancel_requested)
        self.assertTrue(self.run.events.filter(kind="status", content__contains="prerequisite").exists())

    def test_invalid_or_unrelated_prerequisite_does_not_cancel(self):
        prerequisite = Task.objects.create(title="Prerequisite", request="r")
        blocks = LinkType.objects.get(name="Blocks")
        TaskLink.objects.create(source=self.task, target=prerequisite, link_type=blocks)
        status, _ = self.operation(
            "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
            link_type_id=blocks.pk, direction="in",
        )
        self.assertEqual(status, 400)
        status, _ = self.operation(
            "link_task", task_id=prerequisite.pk, target_id=self.task.pk,
            link_type_id=blocks.pk, direction="in",
        )
        self.assertEqual(status, 403)
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)

    def test_resolved_prerequisite_does_not_cancel(self):
        prerequisite = Task.objects.create(title="Finished", request="r", status=Task.Status.DONE)
        status, result = self.operation(
            "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
            link_type_id=LinkType.objects.get(name="Blocks").pk, direction="in",
        )
        self.assertEqual(status, 201, result)
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)

    def test_managed_run_can_block_itself_but_not_other_tasks(self):
        other = Task.objects.create(title="Other", request="r")
        values = {"version": 0, "stage_version": 0, "status": "blocked", "blocked_reason": "Missing access"}
        self.assertEqual(self.operation("update_metadata", task_id=other.pk, **values)[0], 403)
        status, result = self.operation("update_metadata", task_id=self.task.pk, **values)
        self.assertEqual(status, 200, result)
        self.task.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual((self.task.status, self.task.blocked_reason), ("blocked", "Missing access"))
        self.assertTrue(self.run.cancel_requested)

    def test_invalid_block_does_not_cancel(self):
        status, _ = self.operation(
            "update_metadata", task_id=self.task.pk, version=0, stage_version=0, status="blocked", blocked_reason="",
        )
        self.assertEqual(status, 400)
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)

    def test_invalid_dependency_type_does_not_cancel(self):
        prerequisite = Task.objects.create(title="Prerequisite", request="r")
        for type_id in ("invalid", 2 ** 64):
            with self.subTest(type_id=type_id):
                status, _ = self.operation(
                    "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
                    link_type_id=type_id, direction="in",
                )
                self.assertEqual(status, 403)
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)

    def test_interrupted_other_run_prevents_prerequisite_and_cancellation(self):
        prerequisite = Task.objects.create(title="Prerequisite", request="r")
        AgentRun.objects.create(
            task=self.task, task_version=0, status=AgentRun.Status.INTERRUPTED,
            request_snapshot="r", plan_snapshot="p",
        )
        status, _ = self.operation(
            "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
            link_type_id=LinkType.objects.get(name="Blocks").pk, direction="in",
        )
        self.assertEqual(status, 409)
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)
        self.assertFalse(TaskLink.objects.filter(source=prerequisite, target=self.task).exists())

    def test_failed_block_audit_rolls_back_cancellation_and_link(self):
        prerequisite = Task.objects.create(title="Prerequisite", request="r")
        with patch("tasks.models.relations.TaskLink.record_event", side_effect=RuntimeError("audit failure")):
            with self.assertRaisesMessage(RuntimeError, "audit failure"):
                self.operation(
                    "link_task", task_id=self.task.pk, target_id=prerequisite.pk,
                    link_type_id=LinkType.objects.get(name="Blocks").pk, direction="in",
                )
        self.run.refresh_from_db()
        self.assertFalse(self.run.cancel_requested)
        self.assertFalse(TaskLink.objects.filter(source=prerequisite, target=self.task).exists())

    def test_gateway_exposes_all_current_read_operations_explicitly(self):
        self.assertEqual(READ_OPERATIONS, {methods["GET"] for _, _, methods in RESOURCES if "GET" in methods})

    def test_search_and_read_another_tasks_unapproved_plan_and_proposal(self):
        other = Task.objects.create(
            title="Related export", request="Existing export request", plan="Unapproved draft plan",
            stage=Task.Stage.ARCHITECT, approval_state=Task.ApprovalState.SCOPE_APPROVED, status=Task.Status.READY,
        )
        architect = AgentRun.objects.create(
            task=other, task_version=other.version, work_cycle=other.work_cycle,
            stage=Task.Stage.ARCHITECT, status=AgentRun.Status.COMPLETED,
            request_snapshot=other.request, plan_snapshot=other.plan,
        )
        RunEvent.objects.create(run=architect, kind="message", content=(
            "FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN"
        ))
        status, found = self.operation("search_task", query="export", limit=1)
        self.assertEqual(status, 200)
        self.assertEqual(found["results"][0]["id"], other.pk)
        status, detail = self.operation("get_task", task_id=other.pk)
        self.assertEqual(status, 200)
        self.assertEqual(detail["architect_proposal"]["plan"], "Proposed design")
        relation = LinkType.objects.create(name="Gateway relation", outward_description="relates to", inward_description="relates to")
        TaskLink.objects.create(source=other, target=self.task, link_type=relation)
        status, links = self.operation("list_links", task_id=other.pk)
        self.assertEqual(status, 200)
        self.assertEqual(links["results"][0]["target_id"], self.task.pk)
        for field, text in (("plan", "Unapproved draft plan"), ("architect_proposal", "Proposed design")):
            with self.subTest(field=field):
                status, result = self.operation("get_task_text", task_id=other.pk, field=field, offset=3, limit=5)
                self.assertEqual(status, 200)
                self.assertEqual(result["content"], text[3:8])
                self.assertTrue(result["has_more"])

    def test_project_run_can_use_task_conversations(self):
        self.run.task = None
        self.run.stage = AgentRun.PROJECT
        self.run.save(update_fields=["task", "stage"])
        self.assertEqual(self.operation("get_task", task_id=self.task.pk)[0], 200)
        self.assertEqual(self.call("POST", "participants/", {})[0], 200)
        self.assertEqual(self.operation("create_deferred_task", title="Later", request="Separate work")[0], 403)

    def test_running_tasks_are_visible_to_managed_agents_with_current_run_identity(self):
        other = Task.objects.create(title="Other", request="r")
        run = AgentRun.objects.create(
            task=other, stage=other.stage, task_version=other.version,
            status=AgentRun.Status.WAITING, request_snapshot="r", plan_snapshot="p",
        )
        status, data = self.operation("get_running_tasks")
        self.assertEqual(status, 200)
        found = {item["id"]: item for item in data["results"]}
        self.assertTrue(found[self.run.pk]["is_current_run"])
        self.assertFalse(found[run.pk]["is_current_run"])
        self.assertEqual(found[run.pk]["task_title"], "Other")

    def test_managed_run_can_create_an_unapproved_epic_without_changing_its_task(self):
        before = (self.task.version, self.task.stage_version, self.task.stage, self.task.approval_state)
        status, result = self.operation(
            "create_task", kind="epic", title="Improve presentation", request="Investigate rendering costs",
            plan="Measure drivers, scaling, and painting",
        )
        self.assertEqual(status, 201, result)
        epic = Task.objects.get(pk=result["id"])
        self.assertEqual(epic.kind, Task.Kind.EPIC)
        self.assertEqual((epic.status, epic.stage), (Task.Status.READY, Task.Stage.DRAFT))
        self.assertEqual(epic.plan, "Measure drivers, scaling, and painting")
        self.assertIsNone(epic.parent_id)
        self.assertFalse(epic.approvals.exists())
        self.assertFalse(epic.runs.exists())
        event = self.run.events.get(kind="task protocol")
        self.assertEqual(json.loads(event.content)["result"]["id"], epic.pk)
        self.task.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual((self.task.version, self.task.stage_version, self.task.stage, self.task.approval_state), before)
        self.assertFalse(self.run.cancel_requested)
        self.assertEqual(self.operation("approve_request", task_id=epic.pk, version=0, stage_version=0)[0], 403)
        self.assertEqual(self.operation("update_task", task_id=epic.pk, version=0, stage_version=0, plan="Other")[0], 403)

    def test_managed_epic_creation_rejects_invalid_input_and_other_creation_kinds(self):
        for values, expected in (
                ({"kind": "epic", "title": "", "request": "r"}, 400),
                ({"kind": "task", "title": "Task", "request": "r"}, 403),
                ({"kind": "epic", "title": "Epic", "request": "r", "parent_id": self.task.pk}, 403),
        ):
            with self.subTest(values=values):
                self.assertEqual(self.operation("create_task", **values)[0], expected)
        self.assertEqual(Task.objects.count(), 1)
        self.assertFalse(self.run.events.exists())

    def test_managed_mcp_can_create_reviewable_drafts_for_its_current_task(self):
        before = (self.task.version, self.task.stage_version, self.task.stage, self.task.approval_state)
        for source in (None, self.task.pk):
            with self.subTest(source=source):
                status, result = self.operation(
                    "create_deferred_task", title=" Document the ABI ", request=" Separate documentation work ",
                    source_task_id=source,
                )
                self.assertEqual(status, 201, result)
                draft = Task.objects.get(pk=result["id"])
                self.assertEqual((draft.title, draft.request), ("Document the ABI", "Separate documentation work"))
                self.assertEqual((draft.status, draft.stage), (Task.Status.NON_ACCEPTED, Task.Stage.DRAFT))
                self.assertFalse(draft.approvals.exists())
                self.assertFalse(draft.runs.exists())
                self.assertEqual(
                    (draft.deferred_origin.source_run_id, draft.deferred_origin.source_task_id),
                    (self.run.pk, self.task.pk),
                )
                self.assertEqual(result["source_task_id"], self.task.pk)
                self.assertTrue(TaskLink.objects.filter(
                    source=self.task, target=draft, link_type__name="Relates",
                ).exists())
                self.assertTrue(self.run.events.filter(kind="task protocol", content__contains=draft.title).exists())
        self.assertEqual(list(self.run.deferred_tasks.values_list("position", flat=True)), [0, 1])
        self.task.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual((self.task.version, self.task.stage_version, self.task.stage, self.task.approval_state), before)
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)

    def test_managed_drafts_reject_invalid_inputs_and_other_sources_without_partial_writes(self):
        other = Task.objects.create(title="Other", request="r")
        for values, expected in (
                ({"title": "Later", "request": "r", "source_task_id": other.pk}, 403),
                ({"title": "Later", "request": "r", "source_task_id": True}, 400),
                ({"title": "", "request": "r"}, 400),
                ({"title": "Later", "request": "r", "source_run_id": self.run.pk}, 400),
        ):
            with self.subTest(values=values):
                self.assertEqual(self.operation("create_deferred_task", **values)[0], expected)
        for endpoint, payload in (
                ("/api/tasks/deferred/?extra=1", {"title": "Later", "request": "r"}),
                ("/api/tasks/deferred/", None),
                ("/api/tasks/deferred/", {"title": "Later", "request": "r" * 65536}),
        ):
            with self.subTest(endpoint=endpoint, payload_size=len(str(payload))):
                self.assertEqual(conversation_request(self.run.pk, {
                    "method": "POST", "endpoint": endpoint, "payload": payload,
                })[0], 400)
        self.assertFalse(DeferredTask.objects.exists())
        self.assertEqual(Task.objects.count(), 2)
        self.assertFalse(TaskLink.objects.exists())

    def test_mcp_and_response_blocks_share_the_twenty_draft_limit(self):
        from ..deferred import handle_deferred_block

        self.operation("create_deferred_task", title="First", request="Separate work")
        report = {"tasks": [{"title": f"Later {index}", "request": "Separate work"} for index in range(19)]}
        handle_deferred_block(
            self.run.pk, "FLAMETHROWER_DEFERRED_TASKS\n" + json.dumps(report) + "\nEND_FLAMETHROWER_DEFERRED_TASKS",
        )
        self.assertEqual(self.run.deferred_tasks.count(), 20)
        status, result = self.operation("create_deferred_task", title="Too many", request="Separate work")
        self.assertEqual(status, 400)
        self.assertIn("at most 20", result["error"])
        self.assertEqual(self.run.deferred_tasks.count(), 20)

    def test_mcp_drafts_are_rechecked_before_creation_after_cancellation_or_revision_changes(self):
        original_get = AgentRun.objects.select_related

        def cancel_after_initial_read(*args, **kwargs):
            queryset = original_get(*args, **kwargs)
            original = queryset.get

            def get(*args, **kwargs):
                run = original(*args, **kwargs)
                AgentRun.objects.filter(pk=run.pk).update(cancel_requested=True)
                return run

            queryset.get = get
            return queryset

        with patch.object(AgentRun.objects, "select_related", side_effect=cancel_after_initial_read):
            self.assertEqual(self.operation("create_deferred_task", title="Later", request="r")[0], 403)
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False)
        with patch.object(AgentRun.objects, "select_related", side_effect=cancel_after_initial_read):
            self.assertEqual(self.operation("create_task", kind="epic", title="Later", request="r")[0], 403)
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False)
        for field in ("version", "work_cycle"):
            Task.objects.filter(pk=self.task.pk).update(**{field: 1})
            self.assertEqual(self.operation("create_deferred_task", title="Later", request="r")[0], 409)
            self.assertEqual(self.operation("create_task", kind="epic", title="Later", request="r")[0], 409)
            Task.objects.filter(pk=self.task.pk).update(**{field: 0})
        AgentRun.objects.filter(pk=self.run.pk).update(status=AgentRun.Status.COMPLETED)
        self.assertEqual(self.operation("create_deferred_task", title="Later", request="r")[0], 403)
        self.assertEqual(self.operation("create_task", kind="epic", title="Later", request="r")[0], 403)
        self.assertFalse(DeferredTask.objects.exists())
        self.assertEqual(Task.objects.count(), 1)

    def test_gateway_validates_read_requests_and_denies_writes(self):
        for endpoint in (
                "/api/tasks/?limit=1&limit=2", "/api/tasks/?limit=abc",
                f"/api/tasks/{self.task.pk}/?task_id=1", "/api/tasks/?" + "&".join(["a"] * 1001),
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(conversation_request(self.run.pk, {
                    "method": "GET", "endpoint": endpoint, "payload": None,
                })[0], 400)
        for endpoint in (
                "http://example.test/api/tasks/", "//example.test/api/tasks/",
                "/api/tasks/#fragment", "/api/health/", "/admin/", "/api/unknown/",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(conversation_request(self.run.pk, {
                    "method": "GET", "endpoint": endpoint, "payload": None,
                })[0], 403)
        self.assertEqual(conversation_request(self.run.pk, {
            "method": "GET", "endpoint": "/api/tasks/", "payload": {},
        })[0], 400)
        for method, endpoint in (
                ("POST", "/api/tasks/"),
                ("PATCH", f"/api/tasks/{self.task.pk}/"),
                ("DELETE", f"/api/tasks/{self.task.pk}/links/1/"),
                ("POST", f"/api/tasks/{self.task.pk}/links/"),
        ):
            with self.subTest(method=method, endpoint=endpoint):
                self.assertEqual(conversation_request(self.run.pk, {
                    "method": method, "endpoint": endpoint, "payload": {},
                })[0], 403)

    @patch("tasks.rabbit_gateway.MAX_API_RESPONSE_BYTES", 1)
    def test_gateway_rejects_oversized_read_response_without_closing_session(self):
        status, response = self.operation("list_tasks")
        self.assertEqual(status, 413)
        self.assertIn("smaller page", response["error"])
        self.assertEqual(self.call("POST", "participants/", {})[0], 200)

    def test_gateway_denies_reads_for_cancelled_inactive_or_stale_runs(self):
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        self.assertEqual(self.operation("list_tasks")[0], 403)
        self.run.cancel_requested = False
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["cancel_requested", "status"])
        self.assertEqual(self.operation("list_tasks")[0], 403)
        self.run.status = AgentRun.Status.RUNNING
        self.run.save(update_fields=["status"])
        self.task.version += 1
        self.task.save(update_fields=["version"])
        self.assertEqual(self.operation("list_tasks")[0], 409)

    def test_worker_can_join_post_read_and_reply_on_its_task(self):
        status, first = self.call("POST", "participants/", {})
        self.assertEqual(status, 200)
        status, comment = self.call("POST", "comments/", {
            "nickname": first["nickname"], "subject": "Handoff", "body": "API contract is ready.",
        })
        self.assertEqual(status, 201)
        _, second = self.call("POST", "participants/", {})
        status, read = self.call("POST", "comments/read/", {"nickname": second["nickname"]})
        self.assertEqual(status, 200)
        self.assertEqual(read["results"][0]["id"], comment["id"])
        status, reply = self.call("POST", "comments/", {
            "nickname": second["nickname"], "subject": "Received", "body": "Building the client.",
            "reply_to": comment["id"],
        })
        self.assertEqual(status, 201)
        self.assertEqual(reply["reply_to"], comment["id"])

    def test_epic_children_share_parent_conversation(self):
        epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        self.task.parent = epic
        self.task.save(update_fields=["parent"])
        sibling = Task.objects.create(title="Sibling", request="r", parent=epic, stage=Task.Stage.DEVELOPER)
        sibling_run = AgentRun.objects.create(
            task=sibling, task_version=sibling.version, stage=sibling.stage,
            status=AgentRun.Status.RUNNING, request_snapshot="r", plan_snapshot="p",
        )

        def call(run, suffix, payload):
            return conversation_request(run.pk, {
                "method": "POST", "endpoint": f"/api/tasks/{epic.pk}/{suffix}", "payload": payload,
            })

        status, first = call(self.run, "participants/", {})
        self.assertEqual(status, 200)
        status, message = call(self.run, "comments/", {
            "nickname": first["nickname"], "subject": "Task files", "body": "Editing shared.py",
        })
        self.assertEqual(status, 201)
        status, second = call(sibling_run, "participants/", {})
        self.assertEqual(status, 200)
        status, received = call(sibling_run, "comments/read/", {"nickname": second["nickname"]})
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in received["results"]], [message["id"]])
        status, reply = call(sibling_run, "comments/", {
            "nickname": second["nickname"], "subject": "Handoff", "body": "I'll wait.", "reply_to": message["id"],
        })
        self.assertEqual(status, 201)
        self.assertEqual(reply["reply_to"], message["id"])
        self.assertEqual(epic.comments.count(), 2)

    def test_conversation_messages_identify_current_and_previous_runs(self):
        _, first = self.call("POST", "participants/", {})
        _, second = self.call("POST", "participants/", {})
        self.assertNotEqual(first["nickname"], second["nickname"])
        status, message = self.call("POST", "comments/", {
            "nickname": first["nickname"], "subject": "Work", "body": "Editing files.",
        })
        self.assertEqual(status, 201)
        self.assertEqual((message["run_id"], message["run_task_id"], message["run_status"], message["is_current_run"]),
                         (self.run.pk, self.task.pk, AgentRun.Status.RUNNING, True))
        _, result = self.call("POST", "comments/read/", {"nickname": second["nickname"]})
        self.assertTrue(result["results"][0]["is_current_run"])
        _, listing = self.call("GET", "comments/")
        self.assertTrue(listing["results"][0]["is_current_run"])
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        later = AgentRun.objects.create(
            task=self.task, task_version=self.task.version, stage=self.task.stage,
            status=AgentRun.Status.RUNNING, request_snapshot="r", plan_snapshot="p",
        )
        self.run = later
        _, reader = self.call("POST", "participants/", {})
        _, result = self.call("POST", "comments/read/", {"nickname": reader["nickname"]})
        self.assertEqual((result["results"][0]["run_id"], result["results"][0]["run_status"],
                          result["results"][0]["is_current_run"]),
                         (message["run_id"], AgentRun.Status.COMPLETED, False))
        _, reused = self.call("POST", "comments/", {
            "nickname": first["nickname"], "subject": "Taking over", "body": "Continuing work.",
        })
        self.assertEqual((reused["run_id"], reused["is_current_run"]), (later.pk, True))

    def test_conversation_access_extends_to_all_tasks(self):
        grandparent = Task.objects.create(title="Grandparent", request="r", kind=Task.Kind.EPIC)
        epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC, parent=grandparent)
        sibling = Task.objects.create(title="Sibling", request="r", parent=epic)
        other_epic = Task.objects.create(title="Other", request="r", kind=Task.Kind.EPIC)
        self.task.parent = epic
        self.task.save(update_fields=["parent"])
        for other in (grandparent, sibling, other_epic):
            with self.subTest(task=other.pk):
                status, joined = self.operation("join_conversation", task_id=other.pk)
                self.assertEqual(status, 200)
                status, message = self.operation(
                    "post_comment", task_id=other.pk, nickname=joined["nickname"], subject="Files", body="Coordinating",
                )
                self.assertEqual(status, 201)
                self.assertEqual(message["run_id"], self.run.pk)
                status, received = self.operation("read_comments", task_id=other.pk, nickname=joined["nickname"])
                self.assertEqual(status, 200)
                self.assertEqual(received["results"][0]["id"], message["id"])
        self.assertEqual(self.operation("join_conversation", task_id=epic.pk)[0], 200)
        for endpoint, payload, expected in (
                (f"/api/tasks/{epic.pk}/comments/", {"task_id": sibling.pk}, 400),
                (f"/api/tasks/{epic.pk}/request-approval/", {}, 403),
        ):
            status, _ = conversation_request(self.run.pk, {"method": "POST", "endpoint": endpoint, "payload": payload})
            self.assertEqual(status, expected)
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        self.assertEqual(self.operation("join_conversation", task_id=epic.pk)[0], 403)

        self.run.cancel_requested = False
        self.run.save(update_fields=["cancel_requested"])
        self.task.parent = sibling
        self.task.save(update_fields=["parent"])
        self.assertEqual(self.operation("join_conversation", task_id=sibling.pk)[0], 200)
        self.assertEqual(self.operation("join_conversation", task_id=epic.pk)[0], 200)
        self.assertEqual(self.operation("join_conversation", task_id=999999)[0], 404)

    def test_gateway_rejects_other_tasks_mutations_and_inactive_runs(self):
        for endpoint in (
                f"/api/tasks/{self.task.pk}/request-approval/",
                "http://example.test/api/tasks/1/comments/",
        ):
            with self.subTest(endpoint=endpoint):
                status, _ = conversation_request(self.run.pk, {
                    "method": "POST", "endpoint": endpoint, "payload": {},
                })
                self.assertEqual(status, 403)
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        self.assertEqual(self.call("POST", "participants/", {})[0], 403)


FAKE_ACP = r"""
import json, sys
for line in sys.stdin:
    value = json.loads(line)
    if value.get("method") == "permission-test":
        print(json.dumps({"jsonrpc": "2.0", "id": value["id"], "method": "session/request_permission", "params": value["params"]}), flush=True)
        continue
    if value.get("method") == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []}
    elif value.get("method") == "session/new":
        result = {"sessionId": value["params"]["cwd"]}
    else:
        result = value.get("params", {})
    print(json.dumps({"jsonrpc": "2.0", "id": value["id"], "result": result}), flush=True)
"""


@skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "Set test broker URL for live RabbitMQ checks.")
class LiveRabbitTransportTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"],
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.worker = RabbitWorker(
            f"test-{uuid.uuid4().hex}", self.directory.name, [sys.executable, "-u", "-c", FAKE_ACP],
        )
        self.connection = await aio_pika.connect(os.environ["FLAMETHROWER_RABBITMQ_URL"])
        self.channel = await self.connection.channel(publisher_confirms=True, on_return_raises=True)
        queue = await self.channel.declare_queue(
            worker_queue(self.worker.worker_id), exclusive=True, auto_delete=True,
        )
        self.worker.exchange = self.channel.default_exchange
        self.worker.broker_channel = self.channel

        async def consume(message):
            async with message.process(requeue=False):
                await self.worker.handle_message(message)

        await queue.consume(consume)

    async def asyncTearDown(self):
        for channel_id in list(self.worker.channels):
            await self.worker._close(channel_id, notify=False)
        await self.connection.close()

    async def test_real_acp_session_uses_worker_checkout_and_closes_child(self):
        reader, writer = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5)

        class Probe(Client):
            async def session_update(self, session_id, update, **kwargs):
                return None

        connection = connect_worker(Probe(), reader, writer)
        try:
            initialized = await asyncio.wait_for(connection.initialize(protocol_version=1), 10)
            self.assertEqual(initialized.protocol_version, 1)
            session = await asyncio.wait_for(connection.new_session(cwd="WRONG-HOST-PATH", mcp_servers=[]), 10)
            self.assertEqual(session.session_id, str(Path(self.directory.name).resolve()))
            child = self.worker.channels[writer.channel_id].process
        finally:
            await connection.close()
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(child.wait(), 10)
        self.assertIsNotNone(child.returncode)

    async def test_concurrent_sessions_have_isolated_queues_and_independent_close(self):
        first_reader, first = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5)
        second_reader, second = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=6)
        try:
            self.assertNotEqual(first.destination, second.destination)
            self.assertNotEqual(first.queue.name, second.queue.name)
            first.write(b'{"jsonrpc":"2.0","id":11,"method":"echo","params":{"tag":"first"}}\n')
            second.write(b'{"jsonrpc":"2.0","id":22,"method":"echo","params":{"tag":"second"}}\n')
            await asyncio.gather(first.drain(), second.drain())
            first_value, second_value = await asyncio.gather(
                asyncio.wait_for(first_reader.readline(), 10), asyncio.wait_for(second_reader.readline(), 10),
            )
            self.assertEqual(json.loads(first_value)["result"]["tag"], "first")
            self.assertEqual(json.loads(second_value)["result"]["tag"], "second")
            first.close()
            await first.wait_closed()
            self.assertNotIn(first.channel_id, self.worker.channels)
            probe = await self.connection.channel()
            with self.assertRaises(aio_pika.exceptions.ChannelNotFoundEntity):
                await probe.declare_queue(first.destination, passive=True)
            second.write(b'{"jsonrpc":"2.0","id":23,"method":"echo","params":{"tag":"still active"}}\n')
            await second.drain()
            self.assertEqual(json.loads(await asyncio.wait_for(second_reader.readline(), 10))["result"]["tag"], "still active")
        finally:
            first.close()
            second.close()
            await asyncio.gather(first.wait_closed(), second.wait_closed())

    async def test_capacity_refusal_occurs_before_starting_another_process(self):
        self.worker.session_limit = 1
        _, first = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
        try:
            with self.assertRaises(WorkerCapacityUnavailable):
                await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
            self.assertEqual(len(self.worker.channels), 1)
        finally:
            first.close()
            await first.wait_closed()

    async def test_wrong_session_message_only_closes_its_own_queue(self):
        first_reader, first = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
        second_reader, second = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
        try:
            await first.channel.default_exchange.publish(
                aio_pika.Message(
                    body=json.dumps({"type": "ping", "channel_id": second.channel_id}).encode(),
                    timestamp=datetime.now(timezone.utc), expiration=timedelta(seconds=30),
                ),
                routing_key=first.destination, mandatory=True,
            )
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(first_reader.readline(), 10)
            self.assertIn(second.channel_id, self.worker.channels)
            second.write(b'{"jsonrpc":"2.0","id":9,"method":"echo","params":{"tag":"unaffected"}}\n')
            await second.drain()
            self.assertEqual(json.loads(await asyncio.wait_for(second_reader.readline(), 10))["result"]["tag"], "unaffected")
        finally:
            first.close()
            second.close()
            await asyncio.gather(first.wait_closed(), second.wait_closed())

    async def test_open_rejects_an_outdated_worker_instance(self):
        with self.assertRaisesRegex(ConnectionError, "Worker restarted"):
            await open_worker(self.worker.worker_id, instance_id=str(uuid.uuid4()))
        self.assertFalse(self.worker.channels)

    async def test_blocked_session_input_does_not_block_another_session(self):
        _, first = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
        second_reader, second = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id)
        blocked = asyncio.Event()
        release = asyncio.Event()
        write_data = self.worker._write_data

        async def hold_first(channel, value):
            if channel.channel_id == first.channel_id:
                blocked.set()
                await release.wait()
            await write_data(channel, value)

        try:
            with patch.object(self.worker, "_write_data", side_effect=hold_first):
                first.write(b'{"jsonrpc":"2.0","id":1,"method":"echo"}\n')
                await first.drain()
                await asyncio.wait_for(blocked.wait(), 10)
                second.write(b'{"jsonrpc":"2.0","id":2,"method":"echo","params":{"tag":"independent"}}\n')
                await second.drain()
                self.assertEqual(json.loads(await asyncio.wait_for(second_reader.readline(), 10))["result"]["tag"], "independent")
                release.set()
        finally:
            release.set()
            first.close()
            second.close()
            await asyncio.gather(first.wait_closed(), second.wait_closed())

    async def test_concurrent_permission_and_conversation_traffic_stays_with_its_session(self):
        requests = []

        async def handler(message):
            requests.append(message)
            return 200, {"task": message["task_id"]}

        first_reader, first = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5, api_handler=handler)
        second_reader, second = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=6, api_handler=handler)

        async def api_request(writer, task_id):
            gateway = self.worker.channels[writer.channel_id].gateway
            port = gateway.server.sockets[0].getsockname()[1]
            reader, stream = await asyncio.open_connection("127.0.0.1", port)
            stream.write(
                f"GET /api/tasks/{task_id}/comments/ HTTP/1.1\r\n"
                f"Authorization: Bearer {gateway.token}\r\n\r\n".encode()
            )
            await stream.drain()
            response = await asyncio.wait_for(reader.read(), 10)
            stream.close()
            await stream.wait_closed()
            return json.loads(response.split(b"\r\n\r\n", 1)[1])

        try:
            for writer, task_id in ((first, 5), (second, 6)):
                writer.write((json.dumps({
                    "jsonrpc": "2.0", "id": task_id, "method": "permission-test",
                    "params": {"sessionId": f"session-{task_id}"},
                }) + "\n").encode())
            await asyncio.gather(first.drain(), second.drain())
            permission_a, permission_b, api_a, api_b = await asyncio.gather(
                asyncio.wait_for(first_reader.readline(), 10), asyncio.wait_for(second_reader.readline(), 10),
                api_request(first, 5), api_request(second, 6),
            )
            self.assertEqual(json.loads(permission_a)["params"]["sessionId"], "session-5")
            self.assertEqual(json.loads(permission_b)["params"]["sessionId"], "session-6")
            self.assertEqual((api_a, api_b), ({"task": 5}, {"task": 6}))
            self.assertEqual({(r["task_id"], r["endpoint"]) for r in requests}, {
                (5, "/api/tasks/5/comments/"), (6, "/api/tasks/6/comments/"),
            })
        finally:
            first.close()
            second.close()
            await asyncio.gather(first.wait_closed(), second.wait_closed())

    async def test_installed_helper_routes_comments_without_host_runtime_credentials(self):
        requests = []

        async def api_handler(message):
            requests.append(message)
            return 201, {"id": 42, "body": message["payload"]["body"]}

        _, writer = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5, api_handler=api_handler)
        try:
            worker_channel = self.worker.channels[writer.channel_id]
            env = os.environ.copy()
            env["FLAMETHROWER_API_CONNECTION"] = worker_channel.connection_file
            script = Path(__file__).resolve().parents[2] / "flamethrower" / "skill_bundle" / "flamethrower-api" / "scripts" / "flamethrower_api.py"
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(script), "--project", self.directory.name,
                "POST", "/api/tasks/5/comments/",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps({
                "nickname": "Agent", "subject": "Handoff", "body": "Contract ready",
            }).encode()), 20)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), {"id": 42, "body": "Contract ready"})
            self.assertEqual(requests[0]["endpoint"], "/api/tasks/5/comments/")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_worker_loss_interrupts_stream_without_start_replay(self):
        reader, writer = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5)
        try:
            await self.worker._close(writer.channel_id, notify=True)
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(reader.readline(), 10)
            self.assertEqual(len(self.worker.seen_channel_ids), 1)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_malformed_acp_frame_interrupts_and_cleans_up_worker(self):
        reader, writer = await open_worker(self.worker.worker_id, instance_id=self.worker.instance_id, task_id=5)
        try:
            with self.assertLogs("flamethrower.rabbit_transport", level="ERROR"):
                with self.assertRaises(ConnectionError):
                    writer.write(b"not JSON\n")
                    await writer.drain()
                    await asyncio.wait_for(reader.readline(), 10)
            self.assertEqual(len(self.worker.seen_channel_ids), 1)
        finally:
            writer.close()
            await writer.wait_closed()
        self.assertNotIn(writer.channel_id, self.worker.channels)

    async def test_worker_exits_when_broker_connection_closes(self):
        connected = asyncio.get_running_loop().create_future()
        ready = asyncio.Event()
        real_connect = aio_pika.connect

        async def connect(*args, **kwargs):
            connection = await real_connect(*args, **kwargs)
            connected.set_result(connection)
            return connection

        def capture_ready(*args, **kwargs):
            if args and " ready in " in str(args[0]):
                ready.set()

        with patch("aio_pika.connect", side_effect=connect), patch("builtins.print", side_effect=capture_ready):
            worker = asyncio.create_task(run_worker(
                f"disconnect-{uuid.uuid4().hex}", self.directory.name, [sys.executable, "-u", "-c", FAKE_ACP],
            ))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                await connected.result().close()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(worker, 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


COMMENTING_ACP = r"""
import json, re, subprocess, sys
def send(value):
    print(json.dumps(value), flush=True)
def api(method, endpoint, payload):
    result = subprocess.run(
        [sys.executable, "-m", "flamethrower.api_client", "--project", ".", method, endpoint],
        input=json.dumps(payload).encode(), capture_output=True, timeout=20,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return json.loads(result.stdout)
for line in sys.stdin:
    value = json.loads(line)
    method = value.get("method")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []}
    elif method == "session/new":
        result = {"sessionId": "demo-session"}
    elif method == "session/prompt":
        text = value["params"]["prompt"][0]["text"]
        task = re.search(r"Task #(\d+) has a shared", text)[1]
        base = "/api/tasks/" + task + "/"
        nickname = api("POST", base+"participants/", {})["nickname"]
        comments = api("POST", base+"comments/read/", {"nickname": nickname})["results"]
        body = {"nickname": nickname, "subject": "Handoff", "body": sys.argv[1]}
        if comments:
            body["reply_to"] = comments[-1]["id"]
        api("POST", base+"comments/", body)
        send({"jsonrpc":"2.0", "method":"session/update", "params":{
            "sessionId":"demo-session", "update":{"sessionUpdate":"agent_message_chunk",
            "content":{"type":"text","text":"FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"}}
        }})
        result = {"stopReason": "end_turn"}
    else:
        continue
    send({"jsonrpc":"2.0", "id":value["id"], "result":result})
"""


@skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "Set test broker URL for live RabbitMQ checks.")
class RabbitRunIntegrationTests(TestCase):
    def test_two_workers_handoff_through_real_task_comments(self):
        from ..acp import create_run
        from ..agent import run_agent
        from ..agent_scheduler import claim_next_run

        endpoints = [
            AcpEndpoint.objects.create(
                name=name, worker_id=f"test-{uuid.uuid4().hex}", session_limit=1,
            ) for name in ("Windows", "Mac")
        ]
        task = Task.objects.create(
            title="Demo", request="Coordinate through comments.", plan="Use project-relative paths.",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )

        def prepare(endpoint):
            task.selected_acp_endpoint = endpoint
            task.save(update_fields=["selected_acp_endpoint"])
            create_run(
                task, stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=task.request, plan_snapshot=task.plan,
            )
            return claim_next_run()

        def register(worker, endpoint):
            from django.utils import timezone
            from ..models import WorkerPresence

            WorkerPresence.objects.update_or_create(worker_id=endpoint.worker_id, defaults={
                "instance_id": worker.instance_id, "version": 3,
                "session_limit": worker.session_limit, "last_seen": timezone.now(),
            })

        async def scenario(root):
            connection = await aio_pika.connect(os.environ["FLAMETHROWER_RABBITMQ_URL"])
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            workers = []
            try:
                for endpoint in endpoints:
                    project = root / endpoint.name
                    project.mkdir()
                    worker = RabbitWorker(
                        endpoint.worker_id, project,
                        [sys.executable, "-u", "-c", COMMENTING_ACP, endpoint.name],
                    )
                    worker.exchange = channel.default_exchange
                    worker.broker_channel = channel
                    workers.append(worker)
                    queue = await channel.declare_queue(
                        worker_queue(endpoint.worker_id), exclusive=True, auto_delete=True,
                    )

                    async def consume(message, selected=worker):
                        async with message.process(requeue=False):
                            await selected.handle_message(message)

                    await queue.consume(consume)
                    await sync_to_async(register)(worker, endpoint)
                    run = await sync_to_async(prepare)(endpoint)
                    await asyncio.wait_for(run_agent(
                        run.pk, run.initial_prompt, endpoint.pk, run.stage,
                    ), 40)
            finally:
                for worker in workers:
                    for channel_id in list(worker.channels):
                        await worker._close(channel_id, notify=False)
                await connection.close()

        with TemporaryDirectory() as directory, patch("flamethrower.rabbit_presence.discovery_available", return_value=True), patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"],
        }):
            async_to_sync(scenario)(Path(directory))
        runs = list(task.runs.order_by("id"))
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
        comments = list(task.comments.order_by("id"))
        self.assertEqual([comment.body for comment in comments], ["Windows", "Mac"])
        self.assertEqual(comments[1].reply_to_id, comments[0].pk)
        self.assertTrue(comments[0].receipts.exists())
