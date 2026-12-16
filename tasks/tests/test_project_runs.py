import json
from acp.exceptions import RequestError
from acp.schema import NewSessionResponse
from asgiref.sync import async_to_sync, sync_to_async
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from flamethrower.api_routes import operation_request
from .fake_worker import register_test_presence
from ..acp import create_project_run, create_run
from ..agent import run_agent, save_event
from ..agent_scheduler import claim_next_run, recover_interrupted_runs
from ..architect_tasks import handle_task_block
from ..models import ACPUsageSnapshot, AcpEndpoint, AgentLinkProposal, AgentQuestion, AgentRun, LinkType, PermissionRequest, RunEvent, Task, TaskLink
from ..questions import TEXT_SCHEMA, answer_question, create_question
from ..rabbit_gateway import conversation_request


class ProjectRunTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Project ACP", worker_id="test-12345", session_limit=1)
        register_test_presence(self.endpoint)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        self.first = Task.objects.create(title="First", request="first request")
        self.second = Task.objects.create(title="Second", request="second request")
        self.link_type = LinkType.objects.create(
            name="Project test dependency", outward_description="needs project task",
            inward_description="needed by project task",
        )

    def block(self, marker, items):
        return f"FLAMETHROWER_{marker}\n{json.dumps(items)}\nEND_FLAMETHROWER_{marker}"

    def proposal(self, run):
        text = self.block("TASKLINK", [{
            "sourceTaskId": self.first.pk, "destinationTaskId": self.second.pk,
            "linkType": self.link_type.outward_description, "reason": "Evidence of a dependency",
        }])
        return json.loads(handle_task_block(run.pk, text).split("\n", 1)[1].split("\n\n", 1)[0])

    def test_project_run_history_is_accessible_from_task_list(self):
        inquiry = create_project_run("Inspect the project")
        planning = create_project_run("Organize the project", mode=AgentRun.ProjectMode.PLANNING)
        AgentRun.objects.filter(pk=planning.pk).update(status=AgentRun.Status.RUNNING)

        home = self.client.get(reverse("task_list"))
        self.assertContains(home, f'<a class="button secondary" href="{reverse("project_runs")}">Project runs</a>', html=True)
        history = self.client.get(reverse("project_runs"))
        for run in (inquiry, planning):
            self.assertContains(history, reverse("project_run_detail", args=[run.pk]))
            self.assertContains(history, run.request_snapshot)
        self.assertContains(history, "Running")
        self.assertContains(history, "Create and organize work")
        self.assertContains(history, 'id="new-project-run"')

    @patch("tasks.views.project_runs.wake_scheduler")
    def test_submit_persists_independent_prompt_and_filters_completed_and_abandoned(self, wake):
        finished = Task.objects.create(title="Finished", request="r", status=Task.Status.DONE)
        abandoned = Task.objects.create(title="Abandoned", request="r", status=Task.Status.ABANDONED)
        done = Task.objects.create(title="Done", request="r", status=Task.Status.DONE)
        before = Task.objects.count()
        response = self.client.post(reverse("project_runs"), {"question": "Check the task links"})
        run = AgentRun.objects.get(stage=AgentRun.PROJECT)
        self.assertRedirects(response, reverse("project_run_detail", args=[run.pk]))
        self.assertEqual(Task.objects.count(), before)
        self.assertIsNone(run.task_id)
        self.assertEqual(run.status, AgentRun.Status.PENDING)
        self.assertIn(f'"id": {self.first.pk}', run.initial_prompt)
        for task in (finished, abandoned, done):
            self.assertNotIn(f'"id": {task.pk}', run.initial_prompt)
        self.assertIn("FLAMETHROWER_TASKQUERY", run.initial_prompt)
        self.assertIn("Proposals do not create links", run.initial_prompt)
        wake.assert_called_once_with()
        self.assertEqual(self.client.get(reverse("acp_list")).status_code, 200)

    @patch("tasks.views.project_runs.wake_scheduler")
    def test_project_brave_mode_requires_confirmation_and_is_stored_per_run(self, wake):
        response = self.client.post(reverse("project_runs"), {"question": "Investigate", "brave_mode": "on"})
        self.assertContains(response, "Confirm before enabling Brave Mode.", status_code=400)
        self.assertFalse(AgentRun.objects.filter(stage=AgentRun.PROJECT).exists())
        response = self.client.post(reverse("project_runs"), {
            "question": "Investigate", "brave_mode": "on", "confirm_brave_mode": "on",
        })
        run = AgentRun.objects.get(stage=AgentRun.PROJECT)
        self.assertRedirects(response, reverse("project_run_detail", args=[run.pk]))
        self.assertTrue(run.brave_mode)
        self.assertTrue(run.events.filter(kind="human brave mode").exists())
        self.assertFalse(create_project_run("Independent").brave_mode)
        wake.assert_called_once()

    def test_scheduler_uses_shared_endpoint_capacity_and_interrupts_on_restart(self):
        run = create_project_run("Question")
        claimed = claim_next_run()
        self.assertEqual(claimed.pk, run.pk)
        task = Task.objects.create(title="Workflow", request="r", stage="developer", approval_state="plan_approved")
        pending = create_run(task, stage=task.stage, task_version=task.version, request_snapshot="r", plan_snapshot="p")
        self.assertIsNone(claim_next_run())
        AgentRun.objects.filter(pk=run.pk).update(session_id="project-session")
        recover_interrupted_runs()
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertIsNone(claim_next_run())
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.ACKNOWLEDGED)
        self.assertEqual(claim_next_run().pk, pending.pk)

    def test_project_runs_appear_on_endpoint_usage_page(self):
        create_project_run("Question")
        run = claim_next_run()
        ACPUsageSnapshot.objects.create(run=run, cost_amount="0.5", cost_currency="USD")
        response = self.client.get(reverse("credit_reporting"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("project_run_detail", args=[run.pk]))

    def test_query_and_link_proposal_require_human_approval(self):
        run = create_project_run("Review task links")
        run = claim_next_run()
        response = handle_task_block(run.pk, self.block("TASKQUERY", [{"queryId": self.first.pk}]))
        self.assertIn("first request", response)
        self.assertIn('"links"', response)
        result = self.proposal(run)
        proposal = run.link_proposals.get()
        self.assertEqual(result["results"][0]["status"], "proposed")
        self.assertFalse(TaskLink.objects.filter(source=self.first, target=self.second, link_type=self.link_type).exists())
        self.assertEqual(self.client.post(reverse("decide_project_link", args=[proposal.pk]), {"decision": "accept"}).status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.outcome, AgentLinkProposal.Outcome.ACCEPTED)
        self.assertTrue(TaskLink.objects.filter(source=self.first, target=self.second, link_type=self.link_type).exists())
        self.assertTrue(run.events.filter(kind="human link decision").exists())
        self.assertEqual(self.client.post(reverse("decide_project_link", args=[proposal.pk]), {"decision": "accept"}).status_code, 409)

    def test_stale_and_rejected_proposals_never_create_links(self):
        create_project_run("Check")
        run = claim_next_run()
        self.proposal(run)
        proposal = run.link_proposals.get()
        self.second.version += 1
        self.second.save(update_fields=["version"])
        url = reverse("decide_project_link", args=[proposal.pk])
        self.assertEqual(self.client.post(url, {"decision": "accept"}).status_code, 409)
        self.assertFalse(TaskLink.objects.filter(link_type=self.link_type).exists())
        self.assertEqual(self.client.post(url, {"decision": "reject"}).status_code, 302)
        self.assertFalse(TaskLink.objects.filter(link_type=self.link_type).exists())

    def test_changed_relationship_is_not_approved(self):
        create_project_run("Check")
        run = claim_next_run()
        self.proposal(run)
        proposal = run.link_proposals.get()
        self.link_type.outward_description = "Different relationship"
        self.link_type.save(update_fields=["outward_description"])
        response = self.client.post(reverse("decide_project_link", args=[proposal.pk]), {"decision": "accept"})
        self.assertEqual(response.status_code, 409)
        proposal.refresh_from_db()
        self.assertEqual(proposal.outcome, AgentLinkProposal.Outcome.PENDING)
        self.assertFalse(TaskLink.objects.filter(link_type=self.link_type).exists())

    def test_invalid_project_task_blocks_have_no_side_effects(self):
        create_project_run("Check")
        run = claim_next_run()
        for item in (
                {"destinationTaskId": self.second.pk, "linkType": self.link_type.outward_description},
                {"sourceTaskId": self.first.pk, "destinationTaskId": self.first.pk,
                 "linkType": self.link_type.outward_description, "reason": "self"},
                {"sourceTaskId": self.first.pk, "destinationTaskId": self.second.pk,
                 "linkType": "unknown", "reason": "unknown type"},
        ):
            with self.subTest(item=item):
                result = handle_task_block(run.pk, self.block("TASKLINK", [item]))
                self.assertIn('"error"', result)
        self.assertFalse(run.link_proposals.exists())
        self.assertFalse(TaskLink.objects.filter(link_type=self.link_type).exists())

    def test_project_questions_and_permissions_use_existing_actions(self):
        run = create_project_run("Question")
        run = claim_next_run()
        question_id = create_question(run.pk, "Which option?", TEXT_SCHEMA, "turn")
        response = self.client.post(reverse("answer_agent_question", args=[question_id]), {"answer-answer": "Option A"})
        self.assertRedirects(response, reverse("project_run_detail", args=[run.pk]))
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).answer, {"answer": "Option A"})
        permission = PermissionRequest.objects.create(run=run, tool_call={}, options=[
            {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
        ])
        response = self.client.post(reverse("resolve_permission", args=[permission.pk]), {"option": "allow"})
        self.assertRedirects(response, reverse("project_run_detail", args=[run.pk]))
        permission.refresh_from_db()
        self.assertTrue(permission.resolved)

    def test_completed_answer_appears_before_status_even_after_later_events(self):
        run = create_project_run("Question")
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content="Earlier response")
        RunEvent.objects.create(run=run, kind="tool", content="Tool activity")
        RunEvent.objects.create(run=run, kind="message", content="Context before the answer.\nFLAMETHROWER_PROJECT_")
        RunEvent.objects.create(run=run, kind="thought", content="Thinking between response chunks.")
        RunEvent.objects.create(run=run, kind="message", content="ANSWER\n**Final answer**\nEND_FLAMETHROWER_PROJECT_ANSWER")
        RunEvent.objects.create(run=run, kind="human link decision", content="Approved")

        response = self.client.get(reverse("project_run_detail", args=[run.pk]))
        self.assertEqual(response.context["answer"], "Context before the answer.\n\n**Final answer**")
        html = response.content.decode()
        self.assertLess(html.index('id="project-answer"'), html.index('id="run-activity"'))
        self.assertIn("<strong>Final answer</strong>", html)
        self.assertContains(response, "Thinking between response chunks.")

    def test_chat_task_metadata_audit_and_workflow_effects_are_visible(self):
        run = create_project_run("Update task details", mode=AgentRun.ProjectMode.CHAT)
        RunEvent.objects.create(run=run, kind="project task change", content=json.dumps({
            "operation": "update_metadata",
            "input": {"task_id": self.first.pk, "severity": "major"},
            "result": {"id": self.first.pk, "title": self.first.title},
        }))

        response = self.client.get(reverse("project_run_detail", args=[run.pk]))
        self.assertEqual(response.context["changes"][0]["action"], "Updated details")
        self.assertContains(response, "Task changes")
        self.assertContains(response, "severity")
        self.assertContains(response, "invalidate approvals")
        self.assertContains(response, "wake dependent tasks")
        self.assertIn("abandoning a prerequisite may wake dependent tasks", run.initial_prompt)

    def test_unfinished_or_unrecognized_messages_are_not_presented_as_final(self):
        run = create_project_run("Question")
        RunEvent.objects.create(
            run=run, kind="message", content="FLAMETHROWER_PROJECT_ANSWER\nOld answer\nEND_FLAMETHROWER_PROJECT_ANSWER",
        )
        self.assertNotContains(self.client.get(reverse("project_run_detail", args=[run.pk])), 'id="project-answer"')
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="tool", content="A later tool")
        RunEvent.objects.create(run=run, kind="message", content="An incomplete final message")
        self.assertNotContains(self.client.get(reverse("project_run_detail", args=[run.pk])), 'id="project-answer"')


class ProjectRunProtocolTests(TransactionTestCase):
    def setUp(self):
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)

    def test_query_proposal_question_and_completion_in_one_session(self):
        endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        register_test_presence(endpoint)
        first = Task.objects.create(title="First", request="First request")
        second = Task.objects.create(title="Second", request="Second request")
        kind = LinkType.objects.create(name="Dependency test", outward_description="depends on test", inward_description="test dependency of")
        run = create_project_run("Check project links")
        run = claim_next_run()
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="project-session"))
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()
        responses = [
            f'FLAMETHROWER_TASKQUERY\n[{{"queryId": {first.pk}}}]\nEND_FLAMETHROWER_TASKQUERY',
            f'FLAMETHROWER_TASKLINK\n[{{"sourceTaskId": {first.pk}, "destinationTaskId": {second.pk}, '
            f'"linkType": "{kind.outward_description}", "reason": "Dependency"}}]\nEND_FLAMETHROWER_TASKLINK',
            "FLAMETHROWER_QUESTION\nShould I include the details?\nEND_FLAMETHROWER_QUESTION",
            "FLAMETHROWER_PROJECT_ANSWER\nA link was proposed; please review it.\nEND_FLAMETHROWER_PROJECT_ANSWER",
        ]

        async def prompt(**kwargs):
            await save_event(run.pk, "message", responses.pop(0))
            return SimpleNamespace(stop_reason="end_turn", usage=None)

        async def wait(run_id, question_id):
            await sync_to_async(answer_question, thread_sensitive=True)(question_id, {"answer": "Yes"})
            return {"answer": "Yes"}

        connection.prompt = AsyncMock(side_effect=prompt)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection), \
                patch("tasks.agent.wait_for_answer", new=wait):
            async_to_sync(run_agent)(run.pk, run.initial_prompt, endpoint.pk, run.stage)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
        self.assertEqual(connection.prompt.await_count, 4)
        self.assertTrue(run.events.filter(kind="human answer").exists())
        self.assertEqual(run.link_proposals.count(), 1)
        self.assertFalse(TaskLink.objects.filter(link_type=kind).exists())

    def test_restarted_project_run_is_interrupted_without_replay(self):
        endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        register_test_presence(endpoint)
        run = create_project_run("Inspect the project")
        run = claim_next_run()
        question_id = create_question(run.pk, "Earlier question?", TEXT_SCHEMA, "turn")

        recover_interrupted_runs()

        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.CANCELLED)
        self.assertFalse(run.events.filter(kind="human answer").exists())

    @patch("tasks.views.project_chat.wake_scheduler")
    def test_chat_turns_use_fresh_sessions_and_persist_streamed_responses(self, wake_scheduler):
        endpoint = AcpEndpoint.objects.create(name="Chat ACP", worker_id="chat-worker")
        register_test_presence(endpoint)
        session_id = self.client.post(
            reverse("project_chat_sessions"), data=json.dumps({}), content_type="application/json",
        ).json()["session"]["id"]
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(side_effect=[
            NewSessionResponse(session_id="chat-1"), NewSessionResponse(session_id="chat-2"),
        ])
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()
        seen_prompts = []
        current = {}

        async def prompt(**kwargs):
            seen_prompts.append(kwargs["prompt"][0].text)
            if current["number"] == 1 and not current.get("asked"):
                current["asked"] = True
                await save_event(current["run"], "message", "FLAMETHROWER_QUESTION\nWhich option?\nEND_FLAMETHROWER_QUESTION")
                return SimpleNamespace(stop_reason="end_turn", usage=None)
            await save_event(current["run"], "message", "FLAMETHROWER_CHAT_")
            await save_event(current["run"], "message", "ANSWER\nAn answer\nEND_FLAMETHROWER_CHAT_ANSWER")
            return SimpleNamespace(stop_reason="end_turn", usage=None)

        async def answer(run_id, question_id):
            await sync_to_async(answer_question, thread_sensitive=True)(question_id, {"answer": "Option A"})
            return {"answer": "Option A"}

        connection.prompt = AsyncMock(side_effect=prompt)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection), \
                patch("tasks.agent.wait_for_answer", new=answer):
            for number in (1, 2):
                result = self.client.post(
                    reverse("project_chat_turns", args=[session_id]),
                    data=json.dumps({"message": f"Question {number}"}), content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY=f"turn-{number}",
                )
                self.assertEqual(result.status_code, 201)
                run = claim_next_run()
                current["run"] = run.pk
                current["number"] = number
                async_to_sync(run_agent)(run.pk, run.initial_prompt, endpoint.pk, run.stage)
                run.refresh_from_db()
                self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
                self.assertEqual(run.session_id, f"chat-{number}")
                self.assertContains(self.client.get(reverse("project_run_detail", args=[run.pk])), "An answer")
        self.assertEqual(connection.new_session.await_count, 2)
        self.assertEqual(wake_scheduler.call_count, 2)
        self.assertIn("Question 1", seen_prompts[-1])
        self.assertIn("An answer", seen_prompts[-1])
        self.assertIn("Option A", seen_prompts[-1])
        self.assertEqual(len(self.client.get(reverse("project_chat_session", args=[session_id])).json()["turns"][0]["assistant_messages"]), 3)

    def test_chat_provider_error_details_are_visible_and_planning_writes_are_denied(self):
        endpoint = AcpEndpoint.objects.create(name="Chat ACP", worker_id="chat-errors")
        register_test_presence(endpoint)
        run = create_project_run("Question", mode=AgentRun.ProjectMode.CHAT, context_snapshot="[]")
        run = claim_next_run()
        for operation, values in (
                ("create_task", {"title": "No", "request": "No"}),
                ("approve_request", {"task_id": 1, "version": 0, "stage_version": 0}),
        ):
            method, path, payload = operation_request(operation, values)
            self.assertEqual(conversation_request(run.pk, {
                "method": method, "endpoint": path, "payload": payload,
            })[0], 403)
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="chat-error"))
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()
        connection.prompt = AsyncMock(side_effect=RequestError(-32603, "Provider error", {
            "message": "maximum context length exceeded",
        }))
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection):
            async_to_sync(run_agent)(run.pk, run.initial_prompt, endpoint.pk, run.stage)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertIn("maximum context length exceeded", run.error)
        self.assertContains(self.client.get(reverse("project_run_detail", args=[run.pk])), "maximum context length exceeded")
