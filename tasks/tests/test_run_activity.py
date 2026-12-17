import json
from acp.schema import AgentThoughtChunk
from asgiref.sync import async_to_sync
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from django.test import TestCase
from django.urls import reverse

from ..models import ACPUsageSnapshot, AcpEndpoint, AgentRun, PermissionRequest, RunEvent, Task
from ..views.activity import format_activity


class RunActivityPageTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title="Task with sessions", request="Request", plan="Plan")
        self.run = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.DEVELOPER, task_version=self.task.version,
            request_snapshot="Snapshot request", plan_snapshot="## Snapshot plan",
            status=AgentRun.Status.RUNNING, session_id="session-identifier",
        )
        RunEvent.objects.create(run=self.run, kind="message", content="Unique **session activity**.")
        self.detail_url = reverse("task_detail", args=[self.task.pk])
        self.activity_url = reverse("run_activity", args=[self.task.pk, self.run.pk])

    def test_activity_preserves_recorded_timestamps_and_message_merging(self):
        first = self.run.events.get()
        second = RunEvent.objects.create(run=self.run, kind="message", content=" Continued message.")
        tool = RunEvent.objects.create(run=self.run, kind="tool", content="Unformatted tool activity")
        permission = RunEvent.objects.create(run=self.run, kind="permission decision", content="{}")
        other = RunEvent.objects.create(run=self.run, kind="status", content="Status update")
        start = datetime(2026, 11, 25, 5, 37, 15, tzinfo=timezone.utc)
        for index, event in enumerate((first, second, tool, permission, other)):
            RunEvent.objects.filter(pk=event.pk).update(created_at=start + timedelta(seconds=index))

        events = format_activity(list(self.run.events.all()))
        self.assertEqual(len(events), 4)
        self.assertEqual(events[0]["content"], first.content + second.content)
        for item, index in zip(events, (0, 2, 3, 4)):
            timestamp = start + timedelta(seconds=index)
            self.assertEqual(item["created_at"], timestamp)

    def test_activity_run_must_belong_to_the_task(self):
        other = Task.objects.create(title="Other task", request="Other request")
        self.assertEqual(self.client.get(reverse("run_activity", args=[other.pk, self.run.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("run_activity", args=[self.task.pk, self.run.pk + 1])).status_code, 404)

    def test_old_run_links_redirect_and_reject_invalid_selections(self):
        self.assertRedirects(self.client.get(self.detail_url, {"run": self.run.pk}), self.activity_url)
        for selection in ("invalid", self.run.pk + 1):
            self.assertEqual(self.client.get(self.detail_url, {"run": selection}).status_code, 404)

    def test_historical_session_is_not_replaced_by_latest_session(self):
        AgentRun.objects.create(
            task=self.task, task_version=self.task.version, request_snapshot="Latest request",
            plan_snapshot="Latest plan", status=AgentRun.Status.COMPLETED,
        )
        page = self.client.get(self.activity_url)
        self.assertEqual(page.context["run"].pk, self.run.pk)

    def test_run_history_table_shows_each_run_and_its_details(self):
        endpoint = AcpEndpoint.objects.create(name="Test ACP", worker_id="test-worker")
        previous = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.ARCHITECT, task_version=self.task.version,
            work_cycle=2, request_snapshot="r", plan_snapshot="p",
            status=AgentRun.Status.COMPLETED, acp_endpoint=endpoint,
        )
        response = self.client.get(self.detail_url)
        self.assertContains(response, '<table class="summary-task-list index-task-list" aria-label="Run history">')
        self.assertContains(response, '<th scope="col">Stage</th>', html=True)
        self.assertContains(response, f'''
            <tr class="summary-task-row">
                <td><a href="{reverse("run_activity", args=[self.task.pk, previous.pk])}" aria-label="Architect run #{previous.pk}">#{previous.pk}</a></td>
                <td>Architect</td><td>2</td><td>Agent turn complete</td><td><a href="{reverse("acp_detail", args=[endpoint.pk])}">Test ACP</a></td>
            </tr>
        ''', html=True)
        self.assertContains(response, f'''
            <tr class="summary-task-row">
                <td><a href="{self.activity_url}" aria-label="Developer run #{self.run.pk}">#{self.run.pk}</a></td>
                <td>Developer</td><td>{self.run.work_cycle}</td><td>Running</td><td>—</td>
            </tr>
        ''', html=True)

    def test_activity_page_renders_formatted_and_unformatted_tool_events(self):
        RunEvent.objects.create(
            run=self.run, kind="tool",
            content=json.dumps({
                "kind": "execute", "rawInput": {"command": "echo safe"},
                "rawOutput": {"stdout": "private output"},
                "content": [{"type": "content", "content": {"type": "text", "text": "private content"}}],
            }),
        )
        RunEvent.objects.create(run=self.run, kind="tool", content="<script>unsafe()</script>")

        response = self.client.get(self.activity_url)

        self.assertContains(response, "<h2>Tool activity</h2>", html=True)
        self.assertContains(response, "<strong>Command:</strong>", html=True)
        self.assertContains(response, "echo safe")
        self.assertNotContains(response, "private output")
        self.assertNotContains(response, "private content")
        self.assertNotContains(response, "unsafe()")
        self.assertNotContains(response, "Unable to format tool activity")

    def test_activity_page_shows_reported_usage_and_marks_missing_values(self):
        response = self.client.get(self.activity_url)
        self.assertContains(response, "ACP-reported usage")
        self.assertContains(response, "Not reported")
        self.assertContains(response, "Not reported")

        ACPUsageSnapshot.objects.create(
            run=self.run, cost_amount=Decimal("0.125"), cost_currency="USD",
            context_used=40, context_size=100, total_tokens=90, input_tokens=60, output_tokens=30,
        )
        response = self.client.get(self.activity_url)
        self.assertContains(response, "0.125 USD")
        self.assertContains(response, "40")
        self.assertContains(response, "90 total")
        self.assertContains(response, "Not reported")

    def test_markdown_messages_remain_ordered_around_tool_events(self):
        RunEvent.objects.create(run=self.run, kind="message", content="**Before**")
        RunEvent.objects.create(
            run=self.run, kind="tool",
            content='{"kind":"execute","rawInput":{"command":"echo middle"}}',
        )
        RunEvent.objects.create(run=self.run, kind="message", content="*After*")

        response = self.client.get(self.activity_url)
        content = response.content.decode()

        before = content.index("<strong>Before</strong>")
        tool = content.index("echo middle")
        after = content.index("<em>After</em>")
        self.assertLess(before, tool)
        self.assertLess(tool, after)

    def test_tool_events_and_permissions_store_inputs_and_outcomes_only(self):
        from asgiref.sync import async_to_sync
        from ..agent import RunClient
        from ..command_permissions import reported_commands

        client = RunClient(self.run.pk)
        for update in (
                {
                    "sessionUpdate": "tool_call", "toolCallId": "call-1", "kind": "execute",
                    "title": "Run command", "status": "pending",
                },
                {
                    "sessionUpdate": "tool_call_update", "toolCallId": "call-1", "kind": "execute",
                    "title": "Run command", "rawInput": {"command": "echo safe input"},
                    "rawOutput": {"stdout": "private output"}, "status": "in_progress",
                    "locations": [{"path": "safe.py", "content": "private location content"}],
                    "content": [{"type": "content", "content": {"type": "text", "text": "private content"}}],
                },
                {
                    "sessionUpdate": "tool_call_update", "toolCallId": "call-1",
                    "status": "completed", "rawOutput": "another private output",
                },
        ):
            async_to_sync(client.session_update)(
                "session-identifier", type("Update", (), {"model_dump": lambda self, **kwargs: update})(),
            )
            self.assertEqual(self.run.events.filter(kind="tool").count(), 1)

        tool_events = list(self.run.events.filter(kind="tool"))
        self.assertEqual(len(tool_events), 1)
        recorded = json.loads(tool_events[0].content)
        self.assertEqual(tool_events[0].tool_call_id, "call-1")
        self.assertEqual(recorded["toolCallId"], "call-1")
        self.assertEqual(recorded["rawInput"], {"command": "echo safe input"})
        self.assertEqual(recorded["locations"], [{"path": "safe.py"}])
        self.assertEqual(recorded["status"], "completed")
        self.assertEqual(recorded["outcome"], "completed")
        for event in tool_events:
            self.assertNotIn("rawOutput", event.content)
            self.assertNotIn('"content"', event.content)
            self.assertNotIn("private", event.content)

        permission = PermissionRequest.objects.create(
            run=self.run,
            tool_call={
                "toolCallId": "permission-1", "kind": "execute", "title": "Run command",
                "rawInput": {"command": "echo safe input"}, "status": "completed",
                "rawOutput": "private output", "content": [{"text": "private content"}],
                "locations": [{"path": "safe.py", "content": "private location content"}],
                "originToolCall": {
                    "kind": "execute", "title": "Run command", "rawInput": {"command": "echo safe input"},
                    "rawOutput": "private origin output",
                },
            },
            options=[{"optionId": "allow", "kind": "allow_once"}],
        )
        self.assertEqual(permission.tool_call["rawInput"], {"command": "echo safe input"})
        self.assertEqual(reported_commands(permission.tool_call), [["echo", "safe", "input"]])
        self.assertEqual(permission.tool_call["outcome"], "completed")
        self.assertEqual(permission.tool_call["originToolCall"]["rawInput"], {"command": "echo safe input"})
        self.assertNotIn("rawOutput", permission.tool_call)
        self.assertNotIn("content", permission.tool_call)
        self.assertEqual(permission.tool_call["locations"], [{"path": "safe.py"}])
        self.assertNotIn("rawOutput", permission.tool_call["originToolCall"])

        malformed_permission = PermissionRequest.objects.create(
            run=self.run, tool_call=["private malformed permission"], options=[],
        )
        self.assertEqual(malformed_permission.tool_call, {"redacted": True, "outcome": "unknown"})

        decision = RunEvent.objects.create(
            run=self.run, kind="permission decision", content=json.dumps({
                "toolCall": {
                    "toolCallId": "permission-1", "kind": "execute",
                    "rawInput": {"command": "echo safe input"}, "rawOutput": "private output",
                    "content": [{"text": "private content"}],
                },
                "automatic": False, "reason": "User approved.",
                "selectedOption": {
                    "optionId": "allow", "name": "Allow once", "content": "private option content",
                },
                "rawOutput": "private decision output",
            }),
        )
        decision_data = json.loads(decision.content)
        self.assertEqual(decision_data["selectedOption"]["optionId"], "allow")
        self.assertEqual(decision_data["toolCall"]["rawInput"], {"command": "echo safe input"})
        self.assertNotIn("rawOutput", decision_data)
        self.assertNotIn("rawOutput", decision_data["toolCall"])
        self.assertNotIn("content", decision_data["toolCall"])
        self.assertNotIn("content", decision_data["selectedOption"])
        malformed_decision = RunEvent.objects.create(
            run=self.run, kind="permission decision", content="private malformed decision",
        )
        self.assertEqual(
            json.loads(malformed_decision.content),
            {"redacted": True, "decision": "unknown"},
        )

    def test_tool_updates_keep_the_same_row_across_clients_and_runs_are_isolated(self):
        from ..agent import save_tool_event

        async_to_sync(save_tool_event)(self.run.pk, {
            "toolCallId": "shared-id", "kind": "execute",
            "rawInput": {"command": "echo once"}, "status": "pending",
        })
        event = self.run.events.get(kind="tool")
        other = AgentRun.objects.create(task=self.task, task_version=self.task.version, stage=self.run.stage)
        async_to_sync(save_tool_event)(other.pk, {
            "toolCallId": "shared-id", "kind": "read", "status": "completed",
        })
        async_to_sync(save_tool_event)(self.run.pk, {"toolCallId": "shared-id", "status": "failed"})
        async_to_sync(save_tool_event)(self.run.pk, {"toolCallId": "shared-id", "title": "Final description"})
        updated = self.run.events.get(kind="tool")
        self.assertEqual((updated.pk, updated.created_at), (event.pk, event.created_at))
        data = json.loads(updated.content)
        self.assertEqual(data["rawInput"], {"command": "echo once"})
        self.assertEqual((data["status"], data["outcome"]), ("failed", "failed"))
        self.assertEqual(other.events.get().tool_call_id, "shared-id")

    def test_legacy_tool_updates_render_one_card_with_merged_details(self):
        first = RunEvent.objects.create(run=self.run, kind="tool", content=json.dumps({
            "toolCallId": "legacy", "kind": "execute", "title": "Run once",
            "rawInput": {"command": "echo legacy"}, "status": "pending",
        }))
        RunEvent.objects.create(run=self.run, kind="message", content="Between tool updates")
        for update in (
                {"toolCallId": "legacy", "status": "in_progress"},
                {"toolCallId": "legacy", "status": "completed"},
                {"toolCallId": "legacy", "title": "Finished tool"},
        ):
            RunEvent.objects.create(run=self.run, kind="tool", content=json.dumps(update))
        RunEvent.objects.create(run=self.run, kind="tool", content=json.dumps({
            "toolCallId": "different", "kind": "execute", "title": "Different call",
            "rawInput": {"command": "echo legacy"}, "status": "failed",
        }))
        events = format_activity(list(self.run.events.all()))
        tools = [item for item in events if item["kind"] == "tool"]
        self.assertEqual(len(tools), 2)
        self.assertEqual(tools[0]["created_at"], first.created_at)
        self.assertEqual(tools[0]["summary"]["title"], "Finished tool")
        self.assertEqual(tools[0]["summary"]["status"], "completed")
        self.assertEqual(tools[0]["summary"]["outcome"], "completed")
        self.assertEqual(json.loads(tools[0]["content"])["rawInput"], {"command": "echo legacy"})
        response = self.client.get(self.activity_url)
        self.assertContains(response, "<h2>Finished tool</h2>", count=1, html=True)
        self.assertNotContains(response, ">pending<")
        self.assertNotContains(response, ">in_progress<")
        self.assertContains(response, "Between tool updates")

    def test_acp_thought_updates_are_persisted_and_visible_in_activity(self):
        from ..agent import RunClient

        client = RunClient(self.run.pk)
        for content in (
                {"type": "text", "text": "First **thought**"},
                {"type": "text", "text": " continued."},
                {"type": "image", "mimeType": "image/png", "data": "aGVsbG8="},
        ):
            update = AgentThoughtChunk.model_validate({"sessionUpdate": "agent_thought_chunk", "content": content})
            async_to_sync(client.session_update)("session-identifier", update)
        thoughts = list(self.run.events.filter(kind__startswith="thought").values_list("kind", "content"))
        self.assertEqual(thoughts[:2], [("thought", "First **thought**"), ("thought", " continued.")])
        self.assertEqual(thoughts[2][0], "thought content")
        self.assertIn('"data": "aGVsbG8="', thoughts[2][1])
        events = format_activity(list(self.run.events.all()))
        self.assertEqual(events[1]["content"], "First **thought** continued.")
        page = self.client.get(self.activity_url)
        self.assertContains(page, "Agent thinking")
        self.assertContains(page, "First <strong>thought</strong> continued.")
        self.assertContains(page, "Agent thinking attachment")
        self.assertContains(page, "image/png")
