import asyncio
import json
from acp.schema import NewSessionResponse
from asgiref.sync import async_to_sync, sync_to_async
from django.test import TestCase
from django.urls import reverse
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock
from unittest.mock import patch

from flamethrower.api_routes import operation_request
from flamethrower.rabbit_worker import LocalApiGateway
from ..acp import create_project_run
from ..agent import run_agent, save_event
from ..breakdown import EPIC_CHILD_REVISION_PAUSE, accept_breakdown
from ..deferred import complete_run
from ..models import AcpEndpoint, AgentRun, Approval, LinkType, Task, TaskLink
from ..rabbit_gateway import conversation_request


class ProjectPlanningTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Planner", worker_id="planner")
        self.run = create_project_run("Organize this plan", mode=AgentRun.ProjectMode.PLANNING)
        AgentRun.objects.filter(pk=self.run.pk).update(status=AgentRun.Status.RUNNING)

    def operation(self, name, **values):
        method, endpoint, payload = operation_request(name, values)
        return conversation_request(self.run.pk, {"method": method, "endpoint": endpoint, "payload": payload})

    def create_epic(self):
        status, epic = self.operation("create_task", title="Epic", request="Scope", plan="Design", kind="epic")
        self.assertEqual(status, 201)
        return epic

    def create_child(self, epic):
        return self.operation(
            "create_task", title="Child", request="Work", plan="Guidance", kind="task",
            parent_id=epic["id"], parent_version=epic["version"], parent_stage_version=epic["stage_version"],
        )

    @patch("tasks.views.project_runs.wake_scheduler")
    def test_explicit_mode_and_large_plan_are_persisted(self, wake):
        response = self.client.post(reverse("project_runs"), {
            "question": "Plan " * 5000, "mode": "planning",
        })
        self.assertEqual(response.status_code, 302)
        run = AgentRun.objects.order_by("-pk").first()
        self.assertEqual(run.project_mode, AgentRun.ProjectMode.PLANNING)
        self.assertIn("create_task/update_task/link_tasks", run.initial_prompt)
        self.assertIn("parent_stage_version", run.initial_prompt)
        self.assertEqual(len(run.request_snapshot), len("Plan " * 5000) - 1)
        wake.assert_called_once()

    def test_create_edit_and_link_are_immediate_and_audited(self):
        epic = self.create_epic()
        self.assertEqual(epic["status"], Task.Status.READY)
        status, child = self.create_child(epic)
        self.assertEqual(status, 201)
        self.assertEqual((child["parent_id"], child["status"], child["state"]),
                         (epic["id"], Task.Status.READY, Task.ApprovalState.DRAFT))
        self.assertEqual(self.create_child(epic)[0], 409)
        status, edited = self.operation(
            "update_task", task_id=child["id"], version=child["version"],
            stage_version=child["stage_version"], request="Updated work",
        )
        self.assertEqual(status, 200)
        self.assertEqual(edited["request"], "Updated work")
        other = Task.objects.create(title="Existing", request="Existing work")
        relates = LinkType.objects.get(name="Relates")
        status, link = self.operation(
            "link_task", task_id=child["id"], target_id=other.pk, link_type_id=relates.pk, direction="out",
        )
        self.assertEqual(status, 201)
        self.assertTrue(TaskLink.objects.filter(pk=link["id"]).exists())
        self.assertEqual(self.run.events.filter(kind="project task change").count(), 4)
        page = self.client.get(reverse("project_run_detail", args=[self.run.pk]))
        self.assertContains(page, "Changes applied")
        self.assertContains(page, reverse("task_detail", args=[child["id"]]))
        self.assertContains(page, reverse("task_detail", args=[other.pk]))
        self.assertContains(page, relates.outward_description)
        self.assertContains(page, "fields: request")

    def test_capability_is_scoped_and_respects_interruption_and_revisions(self):
        task = Task.objects.create(title="Existing", request="Original")
        AgentRun.objects.filter(pk=self.run.pk).update(project_mode=AgentRun.ProjectMode.INQUIRY)
        self.assertEqual(self.operation("create_task", title="Denied", request="No")[0], 403)
        AgentRun.objects.filter(pk=self.run.pk).update(project_mode=AgentRun.ProjectMode.PLANNING)
        self.assertEqual(self.operation("update_metadata", task_id=task.pk, version=0, stage_version=0, status="ready")[0], 403)
        self.assertEqual(self.operation("update_task", task_id=task.pk, version=1, stage_version=0, request="Stale")[0], 409)
        AgentRun.objects.create(
            task=task, status=AgentRun.Status.INTERRUPTED, request_snapshot="r", plan_snapshot="p", task_version=0,
        )
        self.assertEqual(self.operation("update_task", task_id=task.pk, version=0, stage_version=0, request="No")[0], 409)
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=True)
        self.assertEqual(self.operation("create_task", title="Denied", request="No")[0], 403)
        task.refresh_from_db()
        self.assertEqual(task.request, "Original")

    def test_new_children_on_implementation_epic_need_reconciliation(self):
        epic = Task.objects.create(
            kind=Task.Kind.EPIC, title="Existing", request="r", plan="p",
            stage=Task.Stage.IMPLEMENTATION, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        status, child = self.create_child({"id": epic.pk, "version": epic.version, "stage_version": epic.stage_version})
        self.assertEqual(status, 201)
        self.assertEqual(Task.objects.get(pk=child["id"]).automatic_pause_reason, EPIC_CHILD_REVISION_PAUSE)
        with patch("tasks.agent_scheduler.wake_scheduler"), self.captureOnCommitCallbacks(execute=True):
            status, child = self.operation(
                "approve_request", task_id=child["id"], version=child["version"], stage_version=child["stage_version"],
            )
            self.assertEqual(status, 200)
            status, child = self.operation(
                "approve_plan", task_id=child["id"], version=child["version"], stage_version=child["stage_version"],
            )
            self.assertEqual(status, 200)
        child = Task.objects.get(pk=child["id"])
        self.assertEqual(child.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(child.automatic_pause_reason, EPIC_CHILD_REVISION_PAUSE)
        self.assertFalse(child.runs.exists())

    def test_planner_approves_only_its_created_work_and_starts_runs(self):
        status, task = self.operation("create_task", title="Build", request="Scope", plan="Design", kind="task")
        self.assertEqual(status, 201)
        other = Task.objects.create(title="Existing", request="Existing", plan="Existing plan")
        self.assertEqual(self.operation("approve_request", task_id=other.pk, version=other.version,
                                        stage_version=other.stage_version)[0], 403)
        with patch("tasks.agent_scheduler.wake_scheduler") as wake:
            with self.captureOnCommitCallbacks(execute=True):
                status, task = self.operation(
                    "approve_request", task_id=task["id"], version=task["version"], stage_version=task["stage_version"],
                )
                self.assertEqual(status, 200)
            with self.captureOnCommitCallbacks(execute=True):
                status, task = self.operation(
                    "approve_plan", task_id=task["id"], version=task["version"], stage_version=task["stage_version"],
                )
                self.assertEqual(status, 200)
            wake.assert_called_once()
        created = Task.objects.get(pk=task["id"])
        self.assertEqual((created.status, created.approval_state, created.stage),
                         (Task.Status.READY, Task.ApprovalState.PLAN_APPROVED, Task.Stage.DEVELOPER))
        self.assertEqual(created.runs.get().status, AgentRun.Status.PENDING)
        self.assertTrue(all("MCP agent" in item.content for item in created.approvals.all()))
        self.assertEqual(set(created.approvals.values_list("kind", flat=True)), {Approval.Kind.SCOPE, Approval.Kind.PLAN})
        page = self.client.get(reverse("project_run_detail", args=[self.run.pk]))
        self.assertContains(page, "Request approved")
        self.assertContains(page, "Plan approved")

    def test_completion_requires_created_work_to_be_approved(self):
        status, task = self.operation("create_task", title="Missing plan", request="Scope", kind="task")
        self.assertEqual(status, 400)
        status, task = self.operation("create_task", title="Draft", request="Scope", plan="Design", kind="task")
        self.assertEqual(status, 201)
        with self.assertRaisesMessage(RuntimeError, "unapproved or unavailable"):
            complete_run(self.run.pk, "end_turn")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)
        with patch("tasks.agent_scheduler.wake_scheduler"):
            for action in ("approve_request", "approve_plan"):
                with self.captureOnCommitCallbacks(execute=True):
                    status, task = self.operation(
                        action, task_id=task["id"], version=task["version"], stage_version=task["stage_version"],
                    )
                    self.assertEqual(status, 200)
        Task.objects.filter(pk=task["id"]).update(status=Task.Status.ABANDONED)
        complete_run(self.run.pk, "end_turn")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)

    def test_request_approval_requires_a_plan_even_after_editing(self):
        status, task = self.operation("create_task", title="Work", request="Scope", plan="Design", kind="task")
        self.assertEqual(status, 201)
        status, task = self.operation(
            "update_task", task_id=task["id"], version=task["version"], stage_version=task["stage_version"], plan="",
        )
        self.assertEqual(status, 200)
        status, _ = self.operation(
            "approve_request", task_id=task["id"], version=task["version"], stage_version=task["stage_version"],
        )
        self.assertEqual(status, 409)
        self.assertFalse(Task.objects.get(pk=task["id"]).runs.exists())

    def test_epic_approval_starts_breakdown_with_existing_approved_children(self):
        epic = self.create_epic()
        status, child = self.create_child(epic)
        self.assertEqual(status, 201)
        epic["stage_version"] = child["parent_stage_version"]
        with patch("tasks.agent_scheduler.wake_scheduler") as wake:
            for item in (child, epic):
                for action in ("approve_request", "approve_plan"):
                    with self.captureOnCommitCallbacks(execute=True):
                        status, updated = self.operation(
                            action, task_id=item["id"], version=item["version"], stage_version=item["stage_version"],
                        )
                        self.assertEqual(status, 200)
                        item.update(updated)
            wake.assert_called_once()
        parent = Task.objects.get(pk=epic["id"])
        child_task = Task.objects.get(pk=child["id"])
        self.assertEqual((parent.stage, child_task.approval_state), (Task.Stage.BREAKDOWN, Task.ApprovalState.PLAN_APPROVED))
        self.assertFalse(child_task.runs.exists())
        breakdown_run = parent.runs.get()
        self.assertEqual((breakdown_run.stage, breakdown_run.status), (Task.Stage.BREAKDOWN, AgentRun.Status.PENDING))
        AgentRun.objects.filter(pk=breakdown_run.pk).update(status=AgentRun.Status.COMPLETED)
        breakdown_run.refresh_from_db()
        accept_breakdown(parent, {
            "tasks": [{"key": "a", "existing_id": child["id"], "title": "Child", "request": "Work", "plan": "Guidance"}],
            "links": [],
        }, breakdown_run)
        child_task.refresh_from_db()
        self.assertEqual((child_task.parent_id, child_task.status), (parent.pk, Task.Status.READY))
        self.assertEqual(Task.objects.filter(parent=parent).count(), 1)

    def test_agent_is_reprompted_to_approve_before_finishing(self):
        status, task = self.operation("create_task", title="Work", request="Scope", plan="Design", kind="task")
        self.assertEqual(status, 201)
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="project-session"))
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()
        prompts = []

        async def prompt(**kwargs):
            prompts.append(kwargs["prompt"][0].text)
            if len(prompts) == 2:
                for action in ("approve_request", "approve_plan"):
                    result, updated = await sync_to_async(self.operation, thread_sensitive=True)(
                        action, task_id=task["id"], version=task["version"], stage_version=task["stage_version"],
                    )
                    self.assertEqual(result, 200)
                    task.update(updated)
            await save_event(self.run.pk, "message", "FLAMETHROWER_PROJECT_ANSWER\nDone.\nEND_FLAMETHROWER_PROJECT_ANSWER")
            return SimpleNamespace(stop_reason="end_turn", usage=None)

        connection.prompt = AsyncMock(side_effect=prompt)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection), \
                patch("tasks.agent.dispatch_preflight", return_value=""), \
                patch("tasks.agent.mark_endpoint_checked"):
            async_to_sync(run_agent)(self.run.pk, self.run.initial_prompt, self.endpoint.pk, AgentRun.PROJECT)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED, self.run.error)
        self.assertEqual(len(prompts), 2)
        self.assertIn("not plan-approved", prompts[1])

    def test_editing_approved_content_invalidates_approval(self):
        task = Task.objects.create(
            title="Approved", request="Original", plan="Plan",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        status, _ = self.operation(
            "update_task", task_id=task.pk, version=task.version, stage_version=task.stage_version,
            request="Changed",
        )
        self.assertEqual(status, 200)
        task.refresh_from_db()
        self.assertEqual((task.approval_state, task.stage), (Task.ApprovalState.DRAFT, Task.Stage.DRAFT))
        self.assertIn("reapprove", task.automatic_pause_reason)

    def test_parent_validation_and_hierarchy_links(self):
        epic = self.create_epic()
        status, _ = self.operation("create_task", title="Bad", request="r", kind="epic",
                                   parent_id=epic["id"], parent_version=0, parent_stage_version=0)
        self.assertEqual(status, 400)
        status, child = self.create_child(epic)
        self.assertEqual(status, 201)
        relates = LinkType.objects.get(name="Relates")
        status, _ = self.operation(
            "link_task", task_id=child["id"], target_id=epic["id"], link_type_id=relates.pk, direction="out",
        )
        self.assertGreaterEqual(status, 400)
        self.assertFalse(TaskLink.objects.filter(source_id=child["id"], target_id=epic["id"]).exists())
        self.assertEqual(self.run.events.filter(kind="project task change").count(), 2)

    def test_approving_breakdown_approves_unchanged_planning_child(self):
        epic = Task.objects.create(
            kind=Task.Kind.EPIC, title="Epic", request="Scope", plan="Design",
            stage=Task.Stage.BREAKDOWN, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        child = Task.objects.create(
            kind=Task.Kind.TASK, parent=epic, title="Child", request="Work", plan="Guidance",
            status=Task.Status.NON_ACCEPTED,
        )
        run = AgentRun.objects.create(
            task=epic, stage=Task.Stage.BREAKDOWN, task_version=epic.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.COMPLETED,
        )
        accept_breakdown(epic, {
            "tasks": [{"key": "a", "existing_id": child.pk, "title": "Child", "request": "Work", "plan": "Guidance"}],
            "links": [],
        }, run)
        child.refresh_from_db()
        self.assertEqual((child.status, child.approval_state, child.stage),
                         (Task.Status.READY, Task.ApprovalState.PLAN_APPROVED, Task.Stage.DEVELOPER))


class ProjectPlanningGatewayTests(IsolatedAsyncioTestCase):
    async def test_worker_forwards_patch_to_the_host_gateway(self):
        gateway = LocalApiGateway(None, "session", Path.cwd())
        gateway._proxy = AsyncMock(return_value=(200, {"id": 1}))
        port = await gateway.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            body = json.dumps({"version": 0, "stage_version": 0, "request": "new"}).encode()
            writer.write(
                f"PATCH /api/tasks/1/ HTTP/1.1\r\nAuthorization: Bearer {gateway.token}\r\n"
                f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            )
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
            self.assertIn(b"HTTP/1.1 200", response)
            gateway._proxy.assert_awaited_once_with("PATCH", "/api/tasks/1/", json.loads(body))
        finally:
            await gateway.close()
