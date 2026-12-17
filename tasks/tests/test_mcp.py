import asyncio
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pathlib import Path
from unittest.mock import Mock, patch

from flamethrower import mcp_stdio
from flamethrower.api_routes import RESOURCES, operation_request
from ..forms import TaskForm
from ..mcp_tasks import OPERATIONS
from ..models import AcpEndpoint, AgentRun, Approval, ArchitectCheck, ArchitectCheckDecision, ArchitectInvestigation, DeferredTask, GateDecision, LinkType, \
    PermissionRequest, RunEvent, Task, TaskLink, TaskLinkEvent

TOKEN = "test-token-with-at-least-thirty-two-characters"
EXPECTED_TOOLS = {
    "create_deferred_task", "search_task", "list_tasks", "get_running_tasks", "get_task", "get_task_text", "get_run", "get_run_error", "get_run_event",
    "find_similar_tasks", "create_task", "update_task", "update_task_metadata",
    "list_task_runs", "list_task_gate_decisions", "get_gate_text",
    "list_relationship_types", "list_task_links", "link_tasks", "unlink_tasks",
    "approve_task_request", "approve_task_plan", "accept_architect_plan", "record_task_gate",
    "propose_external_work", "propose_tooling",
    "list_task_decisions", "get_task_decision_text", "list_architect_checks", "get_architect_check",
    "list_architect_check_decisions", "list_architect_check_investigations", "get_architect_check_text",
    "join_task_conversation", "list_task_participants", "post_task_comment", "read_task_comments",
    "wait_for_task_comments", "wait_for_task_reply",
    "read_task_attachment_image", "stage_task_attachment_image",
}


class McpConfigurationTests(TestCase):
    def test_plain_text_configuration_uses_running_environment_and_default_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            scripts = Path(temporary)
            command = scripts / ("flamethrower-mcp.exe" if os.name == "nt" else "flamethrower-mcp")
            command.touch(mode=0o755)
            project = scripts / 'project "with spaces" \u00e9'
            with override_settings(PROJECT_PATH=project), patch("tasks.views.acps.sys.executable", str(scripts / "python")):
                response = self.client.get(reverse("agent_mcp_configuration"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
            instructions, config = response.content.decode().split("\n\n", 1)
            self.assertIn("uses its working directory as the project", instructions)
            self.assertEqual(json.loads(config), {
                "mcpServers": {"flamethrower": {
                    "type": "local", "command": str(command),
                }},
            })

    def test_missing_executable_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch("tasks.views.acps.sys.executable", str(Path(temporary) / "python")):
                response = self.client.get(reverse("agent_mcp_configuration"))
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"MCP executable not found", response.content)

    def test_agent_installation_page_links_mcp_configuration(self):
        response = self.client.get(reverse("skill_index"))
        self.assertContains(response, reverse("agent_mcp_configuration"))
        self.assertContains(response, "These may be different directories")


@override_settings(LOCAL_API_TOKEN=TOKEN)
class McpApiTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.source = Task.objects.create(title="Source", request="Existing export request", plan="A plan")

    def post_json(self, url, data, **headers):
        return self.client.post(url, data=json.dumps(data), content_type="application/json", **headers)

    def test_rest_discovery_and_resource_methods(self):
        response = self.client.get("/api/")
        self.assertEqual(response.status_code, 200)
        discovered = {(item["path"], tuple(item["methods"])) for item in response.json()["resources"]}
        self.assertEqual(discovered, {("/api/" + route, tuple(methods)) for _, route, methods in RESOURCES})
        operations = [operation for _, _, methods in RESOURCES for operation in methods.values()]
        self.assertEqual(set(operations), set(OPERATIONS))
        self.assertEqual(len(operations), len(set(operations)))
        self.assertEqual(self.client.get("/api/", REMOTE_ADDR="192.0.2.1").status_code, 401)
        self.assertEqual(self.client.get("/api/mcp/task/", HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 404)
        self.assertEqual(self.client.put("/api/tasks/", HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 405)
        self.assertEqual(self.client.get("/api/tasks/?limit=1&limit=2", HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 400)
        self.assertEqual(self.client.get("/api/tasks/?limit=true", HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 400)
        self.assertEqual(self.post_json(f"/api/tasks/{self.source.pk}/links/", {
            "task_id": self.source.pk, "target_id": self.source.pk, "link_type_id": 1, "direction": "out",
        }, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 400)

    def test_api_requires_token_and_loopback(self):
        url = reverse("api_deferred_tasks")
        payload = {"title": "Later", "request": "Separate work"}
        self.assertEqual(self.post_json(url, payload).status_code, 401)
        self.assertEqual(self.post_json(url, payload, HTTP_AUTHORIZATION="Bearer incorrect").status_code, 401)
        self.assertEqual(self.post_json(url, payload, HTTP_AUTHORIZATION=f"Bearer {TOKEN}", REMOTE_ADDR="192.0.2.1").status_code, 401)
        self.assertFalse(DeferredTask.objects.exists())
        with override_settings(LOCAL_API_TOKEN=""):
            self.assertEqual(self.post_json(url, payload, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 401)

    def test_work_type_is_removed_from_api(self):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
        response = self.client.get(f"/api/tasks/{self.source.pk}/", **headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("work_type", response.json())
        self.assertNotIn("work_type_id", response.json())
        self.assertEqual(self.client.get("/api/work-types/", **headers).status_code, 404)
        self.assertEqual(self.post_json("/api/tasks/", {
            "title": "New", "request": "Change", "work_type_id": 1,
        }, **headers).status_code, 400)

    def test_health_proves_instance_without_disclosing_token(self):
        challenge = "x" * 32
        response = self.post_json(reverse("api_health"), {"challenge": challenge})
        self.assertEqual(response.status_code, 200)
        expected = hmac.new(TOKEN.encode(), f"{os.getpid()}:{challenge}".encode(), hashlib.sha256).hexdigest()
        from django.conf import settings
        project = os.path.normcase(str(Path(settings.PROJECT_PATH).resolve()))
        project_proof = hmac.new(TOKEN.encode(), f"{os.getpid()}:{challenge}:{project}".encode(), hashlib.sha256).hexdigest()
        self.assertEqual(response.json(), {"pid": os.getpid(), "proof": expected, "project_proof": project_proof})
        self.assertNotIn(TOKEN.encode(), response.content)

    def test_create_without_run_and_optionally_link_source(self):
        url = reverse("api_deferred_tasks")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
        for source in (None, self.source.pk):
            response = self.post_json(url, {"title": " Follow-up ", "request": " Separate work ", "source_task_id": source}, **headers)
            self.assertEqual(response.status_code, 201)
            task = Task.objects.get(pk=response.json()["id"])
            origin = task.deferred_origin
            self.assertEqual((task.status, task.stage, task.relates_indexing), ("non_accepted", "draft", "PENDING"))
            self.assertIsNone(origin.source_run_id)
            self.assertEqual(origin.source_task_id, source)
        link = TaskLink.objects.get()
        self.assertEqual((link.source_id, link.link_type.name), (self.source.pk, "Relates"))

    def test_create_validates_input_without_partial_writes(self):
        url = reverse("api_deferred_tasks")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
        for payload in (
                {"title": "", "request": "r"}, {"title": "t", "request": " "},
                {"title": "t", "request": "r", "source_task_id": True},
                {"title": "t", "request": "r", "extra": 1},
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.post_json(url, payload, **headers).status_code, 400)
        self.assertEqual(self.post_json(url, {"title": "t", "request": "r", "source_task_id": 9999}, **headers).status_code, 404)
        self.assertEqual(self.client.post(url, data="{broken", content_type="application/json", **headers).status_code, 400)
        self.assertEqual(Task.objects.count(), 1)

    def test_search_reuses_board_matching_and_paginates(self):
        Task.objects.create(title="Second", request="r", plan="Export this")
        Task.objects.create(title="Unmatched", request="r")
        url = reverse("api_task_search")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
        first = self.client.get(url, {"query": "EXPORT", "limit": 1}, **headers).json()
        second = self.client.get(url, {"query": "EXPORT", "limit": 1, "offset": 1}, **headers).json()
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        self.assertEqual(len({first["results"][0]["id"], second["results"][0]["id"]}), 2)
        self.assertEqual(self.client.get(url, {"query": ""}, **headers).status_code, 400)
        self.assertEqual(self.client.get(url, {"query": "export", "offset": 10 ** 50}, **headers).status_code, 400)

    def operation(self, name, **data):
        method, url, payload = operation_request(name, data)
        return self.client.generic(method, url, data=json.dumps(payload) if payload is not None else "",
                                   content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    def test_task_operations_require_auth_and_cannot_resolve_permissions_or_change_policy(self):
        url = reverse("api_tasks")
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {TOKEN}", REMOTE_ADDR="192.0.2.1").status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code, 200)
        run = AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="p", status="waiting")
        permission = PermissionRequest.objects.create(
            run=run, tool_call={"kind": "execute"}, options=[{"optionId": "allow", "kind": "allow_once"}],
        )
        for action in ("resolve_permission", "approve_permission", "set_safe_operations", "set_command_prefixes", "set_mcp_rules", "remove_mcp_rule", "start_run"):
            with self.subTest(action=action):
                self.assertEqual(self.post_json(f"/api/{action}/", {"permission_id": permission.pk, "option": "allow"}, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").status_code,
                                 404)
        permission.refresh_from_db()
        self.assertFalse(permission.resolved)

    def test_create_list_and_update_task_preserve_workflow_guards(self):
        response = self.operation("create_task", title="New task", request="Initial request", plan="A plan")
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual((data["status"], data["stage"], data["state"]), ("ready", "draft", "draft"))
        task = Task.objects.get(pk=data["id"])
        self.assertFalse(task.runs.exists())
        self.assertEqual(self.operation("create_task", title="", request="r").status_code, 400)
        self.assertEqual(self.operation("list_tasks", limit=1, status="ready").json()["has_more"], True)
        self.assertEqual(self.operation("list_tasks", limit=True).status_code, 400)
        response = self.operation("update_task", task_id=task.pk, version=0, stage_version=0, request="Updated")
        self.assertEqual(response.status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.request, task.version, task.stage_version), ("Updated", 1, 1))
        self.assertEqual(self.operation("update_task", task_id=task.pk, version=0, stage_version=0, title="Stale").status_code, 409)
        AgentRun.objects.create(task=task, task_version=1, request_snapshot="r", plan_snapshot="p", status="running")
        self.assertEqual(self.operation("update_task", task_id=task.pk, version=1, stage_version=1, title="Active").status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.title, "New task")

    def test_list_tasks_filters_by_kind_and_parent(self):
        epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="r", parent=epic)
        Task.objects.create(title="Other", request="r", parent=epic)
        first = self.operation("list_tasks", parent_id=epic.pk, kind=Task.Kind.TASK, limit=1).json()
        second = self.operation("list_tasks", parent_id=epic.pk, kind=Task.Kind.TASK, limit=1, offset=1).json()
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        self.assertIn(child.pk, {first["results"][0]["id"], second["results"][0]["id"]})
        self.assertEqual(self.operation("list_tasks", parent_id="bad").status_code, 400)
        self.assertEqual(self.operation("list_tasks", kind="bad").status_code, 400)

    def test_running_tasks_include_executing_runs_and_project_sessions(self):
        runs = []
        for status in AgentRun.Status.values:
            runs.append(AgentRun.objects.create(
                task=self.source, task_version=0, status=status,
                request_snapshot="r", plan_snapshot="p", cancel_requested=status == AgentRun.Status.RUNNING,
            ))
        project = AgentRun.objects.create(
            stage=AgentRun.PROJECT, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="project work", plan_snapshot="",
        )
        results = []
        offset = 0
        while True:
            response = self.operation("get_running_tasks", limit=2, offset=offset)
            self.assertEqual(response.status_code, 200)
            data = response.json()
            results.extend(data["results"])
            if not data["has_more"]:
                break
            offset += 2
        self.assertEqual(
            {item["id"] for item in results},
            {run.pk for run in runs if run.status in AgentRun.EXECUTING} | {project.pk},
        )
        task_run = next(item for item in results if item["status"] == AgentRun.Status.RUNNING and item["task_id"])
        self.assertEqual((task_run["task_id"], task_run["task_title"]), (self.source.pk, self.source.title))
        self.assertTrue(task_run["cancel_requested"])
        self.assertIsNone(task_run["is_current_run"])
        project_run = next(item for item in results if item["id"] == project.pk)
        self.assertIsNone(project_run["task_id"])
        self.assertEqual(project_run["request"], "project work")
        self.assertEqual(self.operation("get_running_tasks", limit=0).status_code, 400)
        self.assertEqual(self.operation("get_running_tasks", offset=-1).status_code, 400)

    def test_edit_rejects_run_started_after_initial_activity_check(self):
        original_is_valid = TaskForm.is_valid

        def validate_and_start(form):
            valid = original_is_valid(form)
            AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="", status="running")
            return valid

        with patch.object(TaskForm, "is_valid", validate_and_start):
            response = self.operation("update_task", task_id=self.source.pk, version=0, stage_version=0, title="Changed")
        self.assertEqual(response.status_code, 409)
        self.source.refresh_from_db()
        self.assertEqual(self.source.title, "Source")

    def test_edit_does_not_overwrite_concurrent_acp_selection(self):
        endpoint = AcpEndpoint.objects.create(name="Local", worker_id="test-12345")
        original_is_valid = TaskForm.is_valid

        def validate_and_select(form):
            valid = original_is_valid(form)
            Task.objects.filter(pk=self.source.pk).update(selected_acp_endpoint=endpoint)
            return valid

        with patch.object(TaskForm, "is_valid", validate_and_select):
            response = self.operation("update_task", task_id=self.source.pk, version=0, stage_version=0, title="Changed")
        self.assertEqual(response.status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual((self.source.title, self.source.acp_selection, self.source.selected_acp_endpoint_id), ("Changed", "explicit", endpoint.pk))

    def test_editing_approved_request_invalidates_approval_and_reindexes(self):
        Task.objects.filter(pk=self.source.pk).update(stage="developer", approval_state="plan_approved")
        response = self.operation("update_task", task_id=self.source.pk, version=0, stage_version=0, request="Changed")
        self.assertEqual(response.status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual((self.source.stage, self.source.approval_state), ("draft", "draft"))
        self.assertIn("reapprove", self.source.automatic_pause_reason)
        self.assertEqual((self.source.relates_indexing, self.source.indexing_revision), ("PENDING", 1))

    def test_metadata_and_relationships_use_existing_constraints(self):
        response = self.operation("update_metadata", task_id=self.source.pk, version=0, stage_version=0, status="blocked")
        self.assertEqual(response.status_code, 400)
        self.assertIn("blocked_reason", response.json()["fields"])
        response = self.operation("update_metadata", task_id=self.source.pk, version=0, stage_version=0, status="blocked", blocked_reason="Waiting")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["blocked_reason"], "Waiting")
        self.assertEqual(self.operation("update_metadata", task_id=self.source.pk, version=0, stage_version=0, status="ready").status_code, 409)
        other = Task.objects.create(title="Other", request="r")
        relation = LinkType.objects.get(name="Relates")
        values = {"task_id": self.source.pk, "target_id": other.pk, "link_type_id": relation.pk, "direction": "out"}
        response = self.operation("link_task", **values)
        self.assertEqual(response.status_code, 201)
        link_id = response.json()["id"]
        self.assertEqual(self.operation("link_task", **values).status_code, 409)
        self.assertEqual(self.operation("list_links", task_id=other.pk).json()["results"][0]["id"], link_id)
        self.assertEqual(self.operation("unlink_task", task_id=other.pk, link_id=link_id).status_code, 200)
        self.assertEqual(self.operation("unlink_task", task_id=other.pk, link_id=link_id).status_code, 404)
        self.assertEqual(list(TaskLinkEvent.objects.order_by("id").values_list("action", flat=True)), ["linked", "unlinked"])

    def test_read_task_and_run_events_are_bounded_and_paginated(self):
        run = AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="p", status="completed")
        event = RunEvent.objects.create(run=run, kind="message", content="x" * 6000)
        data = self.operation("get_task", task_id=self.source.pk).json()
        self.assertEqual((data["id"], data["runs"][0]["id"]), (self.source.pk, run.pk))
        self.assertEqual(self.operation("similar_tasks", task_id=self.source.pk).json()["indexing_status"], "PENDING")
        preview = self.operation("get_run", task_id=self.source.pk, run_id=run.pk).json()["events"][0]
        self.assertTrue(preview["content_truncated"])
        self.assertEqual(len(preview["content"]), 2000)
        page = self.operation("get_run_event", task_id=self.source.pk, run_id=run.pk, event_id=event.pk, offset=5000).json()
        self.assertEqual((len(page["content"]), page["has_more"]), (1000, False))
        self.assertEqual(self.operation("get_run_event", task_id=999, run_id=run.pk, event_id=event.pk).status_code, 404)

    def test_architect_history_exposes_human_decisions_and_linked_subanalyst(self):
        architect = AgentRun.objects.create(
            task=self.source, stage="architect", task_version=0, request_snapshot="r", plan_snapshot="", status="completed",
        )
        check = ArchitectCheck.objects.create(
            run=architect, position=0, title="Locking", question="q" * 1500, context="Context",
        )
        second = ArchitectCheck.objects.create(run=architect, position=1, title="Other", question="q", context="c")
        decision = ArchitectCheckDecision.objects.create(
            proposal_check=check, action="resolve", resolved=True, note="n" * 1500,
        )
        analyst = AgentRun.objects.create(
            stage=AgentRun.PROJECT, task=None, task_version=0, request_snapshot="r",
            plan_snapshot="", status="completed", error="e" * 1500,
        )
        ArchitectInvestigation.objects.create(proposal_check=check, run=analyst, direction="d" * 1500)
        event = RunEvent.objects.create(
            run=analyst, kind="message",
            content="FLAMETHROWER_PROJECT_ANSWER\n" + "a" * 1500 + "\nEND_FLAMETHROWER_PROJECT_ANSWER",
        )
        human = RunEvent.objects.create(run=analyst, kind="human answer", content="Human answered.")
        values = {"task_id": self.source.pk, "check_id": check.pk}
        first = self.operation("list_architect_checks", task_id=self.source.pk, run_id=architect.pk, limit=1).json()
        self.assertTrue(first["has_more"])
        self.assertEqual(first["results"][0]["id"], check.pk)
        self.assertTrue(first["results"][0]["question_truncated"])
        self.assertEqual(self.operation("get_architect_check", **values).json()["id"], check.pk)
        self.assertEqual(self.operation("list_architect_checks", task_id=self.source.pk, limit=1, offset=1).json()["results"][0]["id"], second.pk)
        decisions = self.operation("list_architect_check_decisions", **values).json()["results"]
        self.assertEqual((decisions[0]["id"], decisions[0]["recorded_by"], decisions[0]["action"]), (decision.pk, "human", "resolve"))
        self.assertTrue(decisions[0]["note_truncated"])
        investigations = self.operation("list_architect_check_investigations", **values).json()["results"]
        self.assertEqual((investigations[0]["run_id"], investigations[0]["status"]), (analyst.pk, "completed"))
        self.assertTrue(investigations[0]["direction_truncated"])
        for field, extra, expected in (
                ("question", {}, "q"), ("decision_note", {"decision_id": decision.pk}, "n"),
                ("investigation_direction", {"run_id": analyst.pk}, "d"),
                ("investigation_answer", {"run_id": analyst.pk}, "a"),
        ):
            result = self.operation("get_architect_check_text", **values, field=field, offset=1000, **extra).json()
            self.assertEqual((result["content"], result["has_more"]), (expected * 500, False))
        self.assertEqual(self.operation("get_architect_check_text", **values, field="decision_note").status_code, 400)
        self.assertEqual(self.operation("get_architect_check_text", **values, field="question", run_id=analyst.pk).status_code, 400)
        AgentRun.objects.filter(pk=analyst.pk).update(status=AgentRun.Status.RUNNING)
        self.assertEqual(self.operation("get_architect_check_text", **values, field="investigation_answer", run_id=analyst.pk).json()["content"], "")
        run = self.operation("get_run", task_id=self.source.pk, run_id=analyst.pk).json()
        self.assertIsNone(run["task_id"])
        self.assertEqual([item["id"] for item in run["events"]], [event.pk, human.pk])
        self.assertEqual(self.operation("get_run_event", task_id=self.source.pk, run_id=analyst.pk, event_id=human.pk).json()["content"], "Human answered.")
        self.assertEqual(self.operation("get_run_error", task_id=self.source.pk, run_id=analyst.pk, offset=1000).json()["content"], "e" * 500)
        other = Task.objects.create(title="Other task", request="r")
        for operation, extra in (
                ("list_architect_checks", {"run_id": architect.pk}),
                ("get_architect_check", {"check_id": check.pk}),
                ("list_architect_check_decisions", {"check_id": check.pk}),
                ("list_architect_check_investigations", {"check_id": check.pk}),
                ("get_architect_check_text", {"check_id": check.pk, "field": "question"}),
                ("get_run", {"run_id": analyst.pk}), ("get_run_error", {"run_id": analyst.pk}),
                ("get_run_event", {"run_id": analyst.pk, "event_id": human.pk}),
        ):
            with self.subTest(operation=operation):
                self.assertEqual(self.operation(operation, task_id=other.pk, **extra).status_code, 404)
        self.assertEqual(
            self.operation("get_architect_check_text", task_id=self.source.pk, check_id=second.pk, field="investigation_answer", run_id=analyst.pk).status_code, 404)

    def test_task_approval_history_exposes_recorded_content_without_inferred_actor(self):
        decision = Approval.objects.create(task=self.source, kind=Approval.Kind.PLAN, content="MCP agent approved " + "x" * 1500)
        Approval.objects.create(task=self.source, kind=Approval.Kind.STAGE, content="Human changed stage")
        first = self.operation("list_task_decisions", task_id=self.source.pk, limit=1).json()
        second = self.operation("list_task_decisions", task_id=self.source.pk, limit=1, offset=1).json()
        self.assertTrue(first["has_more"])
        self.assertEqual(second["results"][0]["id"], decision.pk)
        self.assertTrue(second["results"][0]["content_truncated"])
        self.assertNotIn("recorded_by", second["results"][0])
        content = self.operation("get_task_decision_text", task_id=self.source.pk, decision_id=decision.pk, offset=1000).json()
        self.assertFalse(content["has_more"])
        self.assertTrue(content["content"].endswith("x" * 100))
        other = Task.objects.create(title="Other task", request="r")
        self.assertEqual(self.operation("get_task_decision_text", task_id=other.pk, decision_id=decision.pk).status_code, 404)

    def test_large_text_has_bounded_previews_and_retrievable_pages(self):
        long_text = "x" * 25001
        Task.objects.filter(pk=self.source.pk).update(request=long_text)
        run = AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="", error=long_text)
        detail = self.operation("get_task", task_id=self.source.pk).json()
        self.assertTrue(detail["request_truncated"])
        self.assertEqual(len(detail["request"]), 20000)
        page = self.operation("get_task_text", task_id=self.source.pk, field="request", offset=20000).json()
        self.assertEqual((len(page["content"]), page["has_more"], page["version"]), (5001, False, 0))
        self.assertEqual(self.operation("get_task_text", task_id=self.source.pk, field="invalid").status_code, 400)
        self.assertTrue(self.operation("get_run", task_id=self.source.pk, run_id=run.pk).json()["error_truncated"])
        page = self.operation("get_run_error", task_id=self.source.pk, run_id=run.pk, offset=20000).json()
        self.assertEqual((len(page["content"]), page["has_more"]), (5001, False))
        search = self.client.get(reverse("api_task_search"), {"query": "Source"}, HTTP_AUTHORIZATION=f"Bearer {TOKEN}").json()
        self.assertTrue(search["results"][0]["request_truncated"])
        self.assertEqual(len(search["results"][0]["request"]), 1000)

    def test_run_gate_and_type_lists_paginate_and_gate_text_is_retrievable(self):
        for index in range(2):
            AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="")
            GateDecision.objects.create(
                task=self.source, task_version=index + 1, stage="testing", result="passed", evidence="e" * 1500,
            )
        for name, args in (("list_task_runs", {"task_id": self.source.pk}),
                           ("list_gate_decisions", {"task_id": self.source.pk}),
                           ("relationship_types", {})):
            first = self.operation(name, limit=1, **args).json()
            second = self.operation(name, limit=1, offset=1, **args).json()
            self.assertTrue(first["has_more"])
            self.assertNotEqual(first["results"][0]["id"], second["results"][0]["id"])
        gate = self.operation("list_gate_decisions", task_id=self.source.pk, limit=1).json()["results"][0]
        self.assertEqual(gate["task_version"], 2)
        self.assertTrue(gate["evidence_truncated"])
        page = self.operation("get_gate_text", task_id=self.source.pk, decision_id=gate["id"], field="evidence", offset=1000).json()
        self.assertEqual((len(page["content"]), page["has_more"]), (500, False))

    def test_maximum_pages_remain_below_transport_limit_with_unicode(self):
        run = AgentRun.objects.create(task=self.source, task_version=0, request_snapshot="r", plan_snapshot="")
        RunEvent.objects.bulk_create([RunEvent(run=run, kind="message", content="\U0001f600" * 3000) for _ in range(100)])
        GateDecision.objects.bulk_create([
            GateDecision(task=self.source, task_version=0, stage="testing", result="passed", evidence="\U0001f600" * 1500, waiver="\U0001f600" * 1500)
            for _ in range(100)
        ])
        for operation, extra in (("get_run", {"run_id": run.pk}), ("list_gate_decisions", {})):
            response = self.operation(operation, task_id=self.source.pk, limit=100, **extra)
            self.assertEqual(response.status_code, 200)
            self.assertLess(len(response.content), 4_000_000)

    def test_architect_history_maximum_pages_remain_below_transport_limit(self):
        run = AgentRun.objects.create(task=self.source, stage="architect", task_version=0, request_snapshot="r", plan_snapshot="")
        checks = [ArchitectCheck(run=run, position=i, title="Check", question="\U0001f600" * 1500, context="\U0001f600" * 1500) for i in range(100)]
        ArchitectCheck.objects.bulk_create(checks)
        check = run.architect_checks.first()
        ArchitectCheckDecision.objects.bulk_create([
            ArchitectCheckDecision(proposal_check=check, action="note", note="\U0001f600" * 1500) for _ in range(100)
        ])
        Approval.objects.bulk_create([Approval(task=self.source, kind=Approval.Kind.STAGE, content="\U0001f600" * 1500) for _ in range(100)])
        for operation, extra in (
                ("list_architect_checks", {}),
                ("list_architect_check_decisions", {"check_id": check.pk}),
                ("list_task_decisions", {}),
        ):
            response = self.operation(operation, task_id=self.source.pk, limit=100, **extra)
            self.assertEqual(response.status_code, 200)
            self.assertLess(len(response.content), 4_000_000)

    @patch("tasks.automation.continue_automatic_task")
    def test_mcp_request_and_plan_approvals_use_versions_and_record_actor(self, continuation):
        response = self.operation("approve_request", task_id=self.source.pk, version=0, stage_version=0)
        self.assertEqual(response.status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual((self.source.stage, self.source.approval_state), ("architect", "scope_approved"))
        self.assertIn("MCP agent", self.source.approvals.get(kind=Approval.Kind.SCOPE).content)
        self.assertEqual(self.operation("approve_plan", task_id=self.source.pk, version=0, stage_version=0).status_code, 409)
        response = self.operation("approve_plan", task_id=self.source.pk, version=self.source.version, stage_version=self.source.stage_version)
        self.assertEqual(response.status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual((self.source.stage, self.source.approval_state), ("developer", "plan_approved"))
        self.assertIn("MCP agent", self.source.approvals.get(kind=Approval.Kind.PLAN).content)
        self.assertEqual(continuation.call_count, 2)

    @patch("tasks.automation.continue_automatic_task")
    def test_mcp_accepts_only_current_architect_proposal_and_records_actor(self, continuation):
        Task.objects.filter(pk=self.source.pk).update(stage="architect", approval_state="scope_approved")
        run = AgentRun.objects.create(
            task=self.source, stage="architect", task_version=0, work_cycle=0,
            request_snapshot="r", plan_snapshot="", status="completed",
        )
        RunEvent.objects.create(run=run, kind="message", content="FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN")
        proposal = self.operation("get_task", task_id=self.source.pk).json()["architect_proposal"]
        values = {
            "task_id": self.source.pk, "version": 0, "stage_version": 0,
            "run_id": run.pk, "report_hash": proposal["report_hash"],
        }
        self.assertEqual(self.operation("accept_plan", **{**values, "report_hash": "0" * 64}).status_code, 409)
        self.assertEqual(self.operation("accept_plan", **values).status_code, 200)
        self.source.refresh_from_db()
        self.assertEqual((self.source.plan, self.source.approval_state), ("Proposed design", "plan_approved"))
        self.assertIn("MCP agent", self.source.approvals.get(kind=Approval.Kind.PLAN).content)
        continuation.assert_called_once_with(self.source.pk)

    @patch("tasks.automation.continue_automatic_task")
    def test_mcp_gate_decisions_require_evidence_and_waiver_and_are_attributed(self, continuation):
        Task.objects.filter(pk=self.source.pk).update(
            stage="testing", approval_state="plan_approved", automatic_pause_reason="Review the gate.",
        )
        values = {"task_id": self.source.pk, "version": 0, "stage_version": 0, "result": "failed", "evidence": "Actual failure", "action": "advance"}
        self.assertEqual(self.operation("record_gate", **values).status_code, 400)
        self.assertFalse(GateDecision.objects.filter(task=self.source).exists())
        response = self.operation("record_gate", **values, waiver="Accepted risk")
        self.assertEqual(response.status_code, 200)
        decision = GateDecision.objects.get(task=self.source)
        self.assertEqual((decision.recorded_by, decision.automatic, decision.waiver), ("mcp", False, "Accepted risk"))
        self.assertEqual(self.operation("list_gate_decisions", task_id=self.source.pk).json()["results"][0]["recorded_by"], "mcp")
        self.assertEqual(self.operation("get_gate_text", task_id=self.source.pk, decision_id=decision.pk, field="waiver").json()["content"], "Accepted risk")
        self.source.refresh_from_db()
        self.assertEqual(self.source.stage, "finished")
        continuation.assert_not_called()


class McpClientTests(TestCase):
    def test_propose_tooling_dispatches_the_registered_tool_to_the_proposal_api(self):
        data = {"purpose": "Build project", "command": "./build.sh", "usage": "Build the approved change", "pitfalls": ""}
        with patch.object(mcp_stdio, "call_api", return_value={"id": 1, "outcome": "pending"}) as call:
            result = asyncio.run(mcp_stdio.server.call_tool("propose_tooling", data))
        call.assert_called_once_with("/api/tooling/proposals/", data, method="POST")
        self.assertIn('"pending"', result[0].text)

    def test_attachment_tools_return_image_and_stage_authorized_bytes(self):
        image = b"\x89PNG\r\n\x1a\nexample"
        response = {"content_type": "image/png", "image_data": base64.b64encode(image).decode()}
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(mcp_stdio, "task_operation", return_value=response) as operation:
            staging = Path(temporary) / "staging"
            result = asyncio.run(mcp_stdio.server.call_tool("read_task_attachment_image", {
                "task_id": 1, "attachment_id": 2,
            }))
            self.assertEqual(result[0].type, "image")
            self.assertEqual(base64.b64decode(result[0].data), image)
            self.assertFalse(staging.exists())
            with patch.dict(os.environ, {"FLAMETHROWER_IMAGE_DIRECTORY": str(staging)}):
                path = Path(mcp_stdio.stage_task_attachment_image(1, 2))
                self.assertEqual(path.parent, staging)
                self.assertEqual(path.read_bytes(), image)
                self.assertEqual((staging / ".gitignore").read_text(), "*\n")
                self.assertNotEqual(path, Path(mcp_stdio.stage_task_attachment_image(1, 2)))
            operation.assert_called_with("get_task_attachment_image", task_id=1, attachment_id=2)

    def test_attachment_tool_rejects_invalid_data_and_propagates_read_errors(self):
        with patch.object(mcp_stdio, "task_operation", return_value={
            "content_type": "image/png", "image_data": "not-base64",
        }):
            with self.assertRaisesMessage(RuntimeError, "invalid image data"):
                mcp_stdio.read_task_attachment_image(1, 2)
        with patch.object(mcp_stdio, "task_operation", side_effect=RuntimeError("HTTP 404")):
            with self.assertRaisesMessage(RuntimeError, "HTTP 404"):
                mcp_stdio.read_task_attachment_image(1, 2)

    def test_staging_rejects_an_unsafe_existing_ignore_file(self):
        image = b"\x89PNG\r\n\x1a\nexample"
        response = {"content_type": "image/png", "image_data": base64.b64encode(image).decode()}
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict(os.environ, {"FLAMETHROWER_IMAGE_DIRECTORY": temporary}), \
                patch.object(mcp_stdio, "task_operation", return_value=response):
            (Path(temporary) / ".gitignore").write_text("")
            with self.assertRaisesMessage(RuntimeError, "not safely ignored"):
                mcp_stdio.stage_task_attachment_image(1, 2)
            self.assertFalse(list(Path(temporary).glob("*.png")))

    def test_image_read_has_separate_bounded_response_limit(self):
        connection = Mock()
        connection.getresponse.return_value.status = 200
        connection.getresponse.return_value.read.return_value = b'{"value":"' + b'a' * 4_000_000 + b'"}'
        self.assertEqual(len(mcp_stdio.request_json(
            connection, "/api/tasks/1/attachments/2/", None, method="GET",
        )["value"]), 4_000_000)
        with self.assertRaisesMessage(RuntimeError, "too large"):
            mcp_stdio.request_json(connection, "/api/tasks/1/", None, method="GET")

    def test_api_validation_details_reach_the_client(self):
        connection = Mock()
        connection.getresponse.return_value.status = 400
        connection.getresponse.return_value.read.return_value = json.dumps({
            "error": "Invalid metadata.", "fields": {"blocked_reason": [{"message": "Explain the constraint."}]},
        }).encode()
        with self.assertRaisesMessage(RuntimeError, "Explain the constraint."):
            mcp_stdio.request_json(connection, "/api/tasks/", {})

    @patch("flamethrower.mcp_stdio.call_api")
    def test_gate_tool_sends_operation_and_decision_action_separately(self, call_api):
        mcp_stdio.record_task_gate(1, 2, 3, "passed", "Verified", "advance")
        call_api.assert_called_once_with("/api/tasks/1/gate-decisions/", {
            "version": 2, "stage_version": 3,
            "result": "passed", "evidence": "Verified", "action": "advance", "waiver": "",
        }, method="POST")

    def test_missing_stale_and_legacy_runtime_records_fail_before_http(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(mcp_stdio, "project_path", Path(temporary)):
            storage = Path(temporary) / ".flamethrower"
            storage.mkdir()
            path = storage / "server.json"
            with self.assertRaisesMessage(RuntimeError, "missing"):
                mcp_stdio.search_task("export")
            with self.assertRaisesMessage(RuntimeError, str(Path(temporary))):
                mcp_stdio.search_task("export")
            path.write_text(json.dumps({"application": "flamethrower", "pid": os.getpid(), "port": 1234}))
            with self.assertRaisesMessage(RuntimeError, "no API token"):
                mcp_stdio.search_task("export")
            path.write_text(json.dumps({"application": "flamethrower", "pid": os.getpid(), "port": 1234, "token": TOKEN}))
            with patch("flamethrower.mcp_stdio.psutil.pid_exists", return_value=False):
                with self.assertRaisesMessage(RuntimeError, "stale"):
                    mcp_stdio.search_task("export")

    def test_worker_connection_file_replaces_project_runtime_record(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(mcp_stdio, "project_path", Path(temporary)):
            connection_file = Path(temporary) / "gateway.json"
            connection_file.write_text(json.dumps({
                "application": "flamethrower", "pid": os.getpid(), "port": 4321, "token": TOKEN,
            }))
            connection = Mock()
            connection.getresponse.return_value.status = 200
            connection.getresponse.return_value.read.return_value = b'{"pid": 1, "proof": "wrong"}'
            with patch.dict(os.environ, {"FLAMETHROWER_API_CONNECTION": str(connection_file)}), \
                    patch("flamethrower.mcp_stdio.http.client.HTTPConnection", return_value=connection) as http:
                with self.assertRaisesMessage(RuntimeError, "not the expected Flamethrower instance"):
                    mcp_stdio.search_task("export")
            http.assert_called_once_with("127.0.0.1", 4321, timeout=10)
            with patch.dict(os.environ, {"FLAMETHROWER_API_CONNECTION": "gateway.json"}):
                with self.assertRaisesMessage(RuntimeError, "absolute path"):
                    mcp_stdio.search_task("export")

    def test_unrelated_server_receives_no_task_data_or_token(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(mcp_stdio, "project_path", Path(temporary)):
            storage = Path(temporary) / ".flamethrower"
            storage.mkdir()
            (storage / "server.json").write_text(json.dumps({
                "application": "flamethrower", "pid": os.getpid(), "port": 1234, "token": TOKEN,
            }))
            connection = Mock()
            connection.getresponse.return_value.status = 200
            connection.getresponse.return_value.read.return_value = b'{"pid": 1, "proof": "wrong"}'
            with patch("flamethrower.mcp_stdio.http.client.HTTPConnection", return_value=connection):
                with self.assertRaisesMessage(RuntimeError, "not the expected Flamethrower instance"):
                    mcp_stdio.create_deferred_task("Private title", "Private request")
            self.assertEqual(connection.request.call_count, 1)
            self.assertNotIn(TOKEN, str(connection.request.call_args))
            self.assertNotIn("Private", str(connection.request.call_args))


class McpStdioIntegrationTests(SimpleTestCase):
    def test_direct_script_initializes_from_another_directory(self):
        async def exercise(project):
            script = Path(mcp_stdio.__file__).resolve()
            params = StdioServerParameters(
                command=sys.executable, args=[str(script), str(project)], cwd=project,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools}, EXPECTED_TOOLS)

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(exercise(Path(temporary)))

    def test_stdio_tools_call_running_launcher_over_http(self):
        setup = """
import django, threading
original = django.setup
def setup(*args, **kwargs):
    original(*args, **kwargs)
    import tasks.similarity
    class Worker:
        def join(self): pass
    tasks.similarity.start_worker = lambda: (threading.Event(), Worker())
django.setup = setup
from flamethrower.launcher import main
main()
"""
        with tempfile.TemporaryDirectory() as temporary:
            project = (Path(temporary) / "flamethrower project").resolve()
            workspace = (Path(temporary) / "agent workspace").resolve()
            project.mkdir()
            workspace.mkdir()
            path = project / ".flamethrower" / "server.json"
            environment = os.environ.copy()
            environment.pop("FLAMETHROWER_API_CONNECTION", None)
            environment.pop("FLAMETHROWER_RABBITMQ_URL", None)
            process = subprocess.Popen(
                [sys.executable, "-c", setup, "--no-browser", str(project)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
            )
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail(f"Launcher exited early: {process.communicate()}")
                    if path.exists():
                        record = json.loads(path.read_text())
                        try:
                            with urllib.request.urlopen(f"http://127.0.0.1:{record['port']}/", timeout=1) as response:
                                if response.status == 200:
                                    break
                        except OSError:
                            pass
                    time.sleep(0.1)
                else:
                    self.fail("Launcher did not start.")

                from flamethrower.skill_installer import install
                skills = install(workspace)
                script = skills / "flamethrower-api" / "scripts" / "flamethrower_api.py"
                direct = subprocess.run(
                    [sys.executable, str(script), "--project", str(project), "POST", "/api/tasks/"],
                    input=json.dumps({"title": "Skill task", "request": "Test direct API"}),
                    text=True, capture_output=True, timeout=20,
                )
                self.assertEqual(direct.returncode, 0, direct.stderr)
                skill_task = json.loads(direct.stdout)
                self.assertEqual(skill_task["title"], "Skill task")
                with urllib.request.urlopen(f"http://127.0.0.1:{record['port']}/agent/mcp", timeout=5) as response:
                    configuration = json.loads(response.read().decode().split("\n\n", 1)[1])["mcpServers"]["flamethrower"]
                self.assertNotIn("args", configuration)

                async def exercise():
                    default_params = StdioServerParameters(
                        command=configuration["command"], args=[], cwd=project,
                    )
                    async with stdio_client(default_params) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            result = await session.call_tool("get_task", {"task_id": skill_task["id"]})
                            self.assertFalse(result.isError)
                            self.assertEqual(json.loads(result.content[0].text)["title"], "Skill task")
                    params = StdioServerParameters(
                        command=configuration["command"], args=[str(project)], cwd=workspace,
                    )
                    async with stdio_client(params) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            tools = await session.list_tools()
                            self.assertEqual({tool.name for tool in tools.tools}, EXPECTED_TOOLS)
                            running = await session.call_tool("get_running_tasks", {"limit": 1})
                            self.assertFalse(running.isError)
                            self.assertEqual(json.loads(running.content[0].text)["results"], [])
                            result = await session.call_tool("get_task", {"task_id": skill_task["id"]})
                            self.assertFalse(result.isError)
                            self.assertEqual(json.loads(result.content[0].text)["title"], "Skill task")
                            first = await session.call_tool("create_deferred_task", {"title": "Export follow-up", "request": "Implement CSV export later."})
                            self.assertFalse(first.isError)
                            created = json.loads(first.content[0].text)
                            self.assertEqual(created["status"], "non_accepted")
                            second = await session.call_tool("create_deferred_task", {
                                "title": "Related follow-up", "request": "A related issue", "source_task_id": created["id"],
                            })
                            self.assertFalse(second.isError)
                            found = await session.call_tool("search_task", {"query": "EXPORT"})
                            self.assertFalse(found.isError)
                            self.assertEqual(json.loads(found.content[0].text)["results"][0]["id"], created["id"])
                            invalid = await session.call_tool("create_deferred_task", {"title": "", "request": "x"})
                            self.assertTrue(invalid.isError)
                            ready = await session.call_tool("create_task", {"title": "Ready task", "request": "A request"})
                            self.assertFalse(ready.isError)
                            task = json.loads(ready.content[0].text)
                            self.assertEqual(task["status"], "ready")
                            joined = await session.call_tool("join_task_conversation", {"task_id": task["id"]})
                            self.assertFalse(joined.isError)
                            nickname = json.loads(joined.content[0].text)["nickname"]
                            posted = subprocess.run(
                                [sys.executable, str(script), "--project", str(project), "POST", f"/api/tasks/{task['id']}/comments/"],
                                input=json.dumps({"nickname": nickname, "subject": "Hello", "body": "Shared through curl"}),
                                text=True, capture_output=True, timeout=20,
                            )
                            self.assertEqual(posted.returncode, 0, posted.stderr)
                            read = await session.call_tool("read_task_comments", {"task_id": task["id"], "nickname": nickname})
                            self.assertFalse(read.isError)
                            self.assertEqual(json.loads(read.content[0].text)["results"][0]["body"], "Shared through curl")
                            other = await session.call_tool("join_task_conversation", {"task_id": task["id"]})
                            other_nickname = json.loads(other.content[0].text)["nickname"]
                            waiting = asyncio.create_task(session.call_tool("wait_for_task_comments", {
                                "task_id": task["id"], "nickname": nickname, "timeout": 5,
                            }))
                            await asyncio.sleep(.3)
                            posted = await asyncio.to_thread(
                                subprocess.run,
                                [sys.executable, str(script), "--project", str(project), "POST", f"/api/tasks/{task['id']}/comments/"],
                                input=json.dumps({"nickname": other_nickname, "subject": "Reply", "body": "Hello"}),
                                text=True, capture_output=True, timeout=20,
                            )
                            self.assertEqual(posted.returncode, 0, posted.stderr)
                            received = await asyncio.wait_for(waiting, timeout=10)
                            self.assertFalse(received.isError)
                            self.assertEqual(json.loads(received.content[0].text)["results"][0]["body"], "Hello")
                            for name in ("list_architect_checks", "list_task_decisions"):
                                history = await session.call_tool(name, {"task_id": task["id"]})
                                self.assertFalse(history.isError)
                                self.assertEqual(json.loads(history.content[0].text)["results"], [])
                            updated = await session.call_tool("update_task", {
                                "task_id": task["id"], "version": task["version"], "stage_version": task["stage_version"],
                                "title": "Updated task",
                            })
                            self.assertFalse(updated.isError)
                            updated_task = json.loads(updated.content[0].text)
                            self.assertEqual(updated_task["title"], "Updated task")
                            external = await session.call_tool("propose_external_work", {
                                "task_id": task["id"], "version": updated_task["version"],
                                "stage_version": updated_task["stage_version"],
                                "events": [{"stage": "developer", "actor": "External agent", "description": "Implemented"}],
                                "testing": {"result": "passed", "evidence": "Tests passed", "waiver": ""},
                            })
                            self.assertFalse(external.isError)
                            self.assertEqual(json.loads(external.content[0].text)["outcome"], "pending")
                            current = await session.call_tool("get_task", {"task_id": task["id"]})
                            self.assertFalse(json.loads(current.content[0].text)["finished"])
                            forbidden = await session.call_tool("approve_permission", {"permission_id": 1})
                            self.assertTrue(forbidden.isError)

                asyncio.run(exercise())
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                process.communicate()
