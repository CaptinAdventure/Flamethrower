import json
import socket
import threading
from acp.exceptions import RequestError
from asgiref.sync import async_to_sync, sync_to_async
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import patch

from .fake_worker import open_test_worker, register_test_presence
from ..acp import create_run
from ..agent_scheduler import claim_next_run
from ..automation import continue_automatic_run
from ..deferred import complete_run, parse_deferred_tasks
from ..models import AcpEndpoint, AgentQuestion, AgentRun, LinkType, PermissionRequest, RunEvent, Task
from ..questions import OTHER_CHOICE, QuestionForm, TEXT_SCHEMA, answer_question, create_question, override_completion, validate_question_schema
from ..recommendations import architect_plan, developer_complete, final_agent_report, question_text


class MarkerParsingTests(SimpleTestCase):
    def test_inline_marker_mentions_do_not_invalidate_terminal_blocks(self):
        cases = (
            (architect_plan, "FLAMETHROWER_ARCHITECT_PLAN", "Use the marker in the plan.", "Use the marker in the plan."),
            (question_text, "FLAMETHROWER_QUESTION", "Which option?", "Which option?"),
        )
        for parser, marker, body, expected in cases:
            with self.subTest(marker=marker):
                text = f"The previous response omitted `{marker}`.\n{marker}\n{body}\nEND_{marker}"
                self.assertEqual(parser(text), expected)
                self.assertEqual(parser(text.replace("\n", "\r\n")), expected)
                self.assertEqual(parser(text + f"\n{marker}\n{body}\nEND_{marker}"), "")
        self.assertTrue(developer_complete(
            "The previous fixture omitted `FLAMETHROWER_DEVELOPER_COMPLETE`.\n"
            "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"
        ))
        self.assertFalse(developer_complete(
            "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE\n"
            "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"
        ))

    def test_gate_requires_unique_marker_lines_but_allows_mentions(self):
        gate = {
            "result": "unverified", "recommendation": "hold", "summary": "FLAMETHROWER_GATE_RECOMMENDATION",
            "evidence": "Not run", "untested": "All", "reason": "Needs review",
        }
        block = "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(gate) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        event = lambda text: [SimpleNamespace(kind="message", content=text)]
        self.assertEqual(final_agent_report(event("Mention `FLAMETHROWER_GATE_RECOMMENDATION`.\n" + block))["recommendation"], gate)
        self.assertIsNone(final_agent_report(event(block + "\n" + block))["recommendation"])

    def test_gate_accepts_inline_or_missing_closing_marker_only_for_complete_reports(self):
        gate = {
            "result": "failed", "recommendation": "rework",
            "summary": "The closing marker END_FLAMETHROWER_GATE_RECOMMENDATION is mentioned here.",
            "evidence": "Two failures", "untested": "Browser", "reason": "Rework needed",
        }
        start, end = "FLAMETHROWER_GATE_RECOMMENDATION", "END_FLAMETHROWER_GATE_RECOMMENDATION"
        body = json.dumps(gate)
        event = lambda text: [SimpleNamespace(kind="message", content=text)]
        for text in (
                f"{start}{body}{end}",
                f"Final report: {start} {body} {end}  ",
                f"{start}\n{body} {end}",
                f"{start}\n{body}",
        ):
            with self.subTest(text=text):
                self.assertEqual(final_agent_report(event(text))["recommendation"], gate)
        for text in (
                f"{start}{body[:-1]}",
                f"{start}{body}{end} extra text",
                f"{start}{body} extra text",
                f"{start}{body}{end}\n{start}{body}{end}",
                f"{start}{{invalid}}{end}",
        ):
            with self.subTest(text=text):
                self.assertIsNone(final_agent_report(event(text))["recommendation"])

    def test_gate_narrative_is_separate_from_a_valid_recommendation(self):
        gate = {
            "result": "failed", "recommendation": "rework", "summary": "Hover broken",
            "evidence": "Same colors", "untested": "Browser", "reason": "Fix contrast",
        }
        block = "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(gate) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        event = lambda text: [SimpleNamespace(kind="message", content=text)]
        report = final_agent_report(event("Finding: affected controls at app.css:267.\n" + block))
        self.assertEqual(report["narrative"], "Finding: affected controls at app.css:267.")
        self.assertEqual(report["recommendation"], gate)
        self.assertEqual(final_agent_report(event(block))["narrative"], "")
        self.assertEqual(final_agent_report(event("Finding\n" + block + "\nextra"))["narrative"], "")

    def test_thoughts_do_not_interrupt_or_supply_final_response_markers(self):
        event = lambda kind, content: SimpleNamespace(kind=kind, content=content)
        events = [
            event("message", "Done.\nFLAMETHROWER_DEVELOPER_"),
            event("thought", "FLAMETHROWER_QUESTION\nNot a real question\nEND_FLAMETHROWER_QUESTION"),
            event("message", "COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"),
            event("thought content", '{"type":"image"}'),
        ]
        report = final_agent_report(events)
        self.assertTrue(developer_complete(report["text"]))
        self.assertNotIn("Not a real question", report["text"])
        self.assertEqual(final_agent_report([event("thought", "FLAMETHROWER_DEVELOPER_COMPLETE")])["text"], "")


class QuestionTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title="Question", request="A request", plan="A plan")
        self.run = AgentRun.objects.create(
            task=self.task, task_version=0, request_snapshot="r", plan_snapshot="p", status="running",
        )

    def test_form_validates_choices_types_and_required_values(self):
        schema = {
            "type": "object",
            "properties": {
                "engine": {"type": "string", "oneOf": [{"const": "pg", "title": "Postgres"}, {"const": "sqlite", "title": "SQLite"}]},
                "retry": {"type": "integer", "minimum": 1},
                "enabled": {"type": "boolean"},
                "features": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
            },
            "required": ["engine", "retry", "enabled", "features"],
        }
        form = QuestionForm(schema, {
            "engine": "pg", "retry": "2", "enabled": "false", "features": ["a", "b"],
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.content, {"engine": "pg", "retry": 2, "enabled": False, "features": ["a", "b"]})
        form = QuestionForm(schema, {"engine": "pg", "retry": "0", "enabled": "false", "features": ["a"]})
        self.assertFalse(form.is_valid())
        self.assertIn("retry", form.errors)

    def test_choice_questions_accept_typed_answers(self):
        schema = {
            "type": "object",
            "properties": {
                "color": {"type": "string", "default": "green", "oneOf": [
                    {"const": "red", "title": "Red", "description": "Often associated with heat"},
                    {"const": "green", "title": "Green"},
                ]},
                "features": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
            },
            "required": ["color"],
        }
        questions = QuestionForm(schema, prefix="answer").questions()
        self.assertEqual([q["number"] for q in questions], [1, 2])
        self.assertEqual([(o["title"], o["recommended"], o["selected"]) for o in questions[0]["options"]],
                         [("Red", False, False), ("Green", True, True)])
        self.assertEqual(questions[0]["options"][0]["description"], "Often associated with heat")
        self.assertIsNotNone(questions[1]["other"])

        form = QuestionForm(schema, {
            "color": OTHER_CHOICE, "color--other": " Blue ", "features": ["a", OTHER_CHOICE], "features--other": "c",
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.content, {"color": "Blue", "features": ["a", "c"]})
        form = QuestionForm(schema, {"color": OTHER_CHOICE, "color--other": ""})
        self.assertFalse(form.is_valid())
        self.assertIn("color--other", form.errors)

        question_id = create_question(self.run.pk, "Pick", schema, "acp")
        answer_question(question_id, {"color": "Blue", "features": ["c"]})
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).answer["color"], "Blue")

    def test_question_page_renders_sections_with_other_answer(self):
        schema = {"type": "object", "properties": {
            "color": {"type": "string", "title": "What color do you prefer", "enum": ["Red", "Green"]},
            "why": {"type": "string", "title": "Describe your choice"},
        }}
        create_question(self.run.pk, "Pick", schema, "acp")
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "Question 1 of 2")
        self.assertContains(response, "Question 2 of 2")
        self.assertContains(response, "Other, type your own")
        self.assertContains(response, f'value="{OTHER_CHOICE}"')

    def test_answer_is_recorded_once_and_waiting_permission_remains(self):
        permission = PermissionRequest.objects.create(run=self.run, tool_call={}, options=[])
        question_id = create_question(self.run.pk, "Which option?", TEXT_SCHEMA, "turn")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.WAITING_ANSWER)
        answer_question(question_id, {"answer": "Option A"})
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.WAITING)
        self.task.refresh_from_db()
        self.assertIn("permission request", self.task.automatic_pause_reason)
        self.assertEqual(json.loads(self.run.events.get(kind="human answer").content)["answer"], {"answer": "Option A"})
        with self.assertRaisesMessage(ValueError, "no longer pending"):
            answer_question(question_id, {"answer": "Another"})
        permission.resolved = True
        permission.save(update_fields=["resolved"])
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).answer, {"answer": "Option A"})

    def test_answer_rejects_stale_invalid_and_cancelled_requests(self):
        question_id = create_question(self.run.pk, "Question?", TEXT_SCHEMA, "turn")
        url = reverse("answer_agent_question", args=[question_id])
        self.assertEqual(Client(enforce_csrf_checks=True).post(url, {"answer-answer": "yes"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"answer-answer": ""}).status_code, 400)
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        self.assertEqual(self.client.post(url, {"answer-answer": "yes"}).status_code, 409)
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.PENDING)

    def test_invalid_schemas_are_rejected(self):
        schemas = [
            {"type": "object", "properties": {"x": {"type": "string"}}, "required": [{}]},
            {"type": "object", "properties": {"x": {"type": "array", "items": {"enum": 1, "anyOf": []}}}},
            {"type": "object", "properties": {"x": {"type": "object"}}},
            {"type": "object", "properties": {"x": {"type": "number", "enum": ["1"]}}},
            {"type": "object", "properties": {"x": {"type": "string", "$ref": "https://example.invalid"}}},
            {"type": "object", "properties": {"x": {"type": "string", "$dynamicRef": "https://example.invalid"}}},
        ]
        for schema in schemas:
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                validate_question_schema(schema)
        self.assertFalse(self.run.questions.exists())

    def test_boolean_defaults_and_optional_fields(self):
        schema = {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean", "default": False},
                "note": {"type": "string"},
            },
        }
        self.assertEqual(QuestionForm(schema).fields["enabled"].initial, "false")
        form = QuestionForm(schema, {"enabled": "false", "note": ""})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.content, {"enabled": False})

    def test_cancellation_cancels_pending_question(self):
        from ..agent import wait_for_answer

        question_id = create_question(self.run.pk, "Question?", TEXT_SCHEMA, "turn")
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        self.assertIsNone(async_to_sync(wait_for_answer)(self.run.pk, question_id))
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.CANCELLED)

    def test_completion_override_is_only_offered_for_review_prompts(self):
        question_id = create_question(self.run.pk, "Which option?", TEXT_SCHEMA, "turn")
        url = reverse("override_agent_completion", args=[question_id])
        self.assertNotContains(self.client.get(reverse("task_detail", args=[self.task.pk])), url)
        self.assertEqual(self.client.post(url, {"version": 0, "stage_version": 0}).status_code, 409)
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.PENDING)

    def test_fallback_shows_last_response_and_run_link_for_existing_questions(self):
        RunEvent.objects.create(run=self.run, kind="message", content="Old response")
        RunEvent.objects.create(run=self.run, kind="human answer", content="Previous answer")
        RunEvent.objects.create(run=self.run, kind="message", content="The plan lacks ")
        RunEvent.objects.create(run=self.run, kind="thought", content="Private thought")
        RunEvent.objects.create(run=self.run, kind="message", content="an ownership contract.")
        RunEvent.objects.create(run=self.run, kind="tool", content="Tool activity")
        create_question(
            self.run.pk,
            "The agent did not provide a recognized completion or question. Review the run activity and provide guidance before it continues.",
            TEXT_SCHEMA, "turn",
        )
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "Agent response needs review")
        self.assertNotContains(response, "Agent needs your answer")
        self.assertContains(response, reverse("cancel_run", args=[self.run.pk]))
        self.assertContains(response, "Latest agent response")
        self.assertContains(response, "The plan lacks an ownership contract.")
        self.assertContains(response, reverse("run_activity", args=[self.task.pk, self.run.pk]))
        self.assertNotContains(response, "Private thought")
        self.assertNotContains(response, "Old response")

    def test_agent_question_offers_cancel_without_mislabeling_it_as_review(self):
        create_question(self.run.pk, "Which option?", TEXT_SCHEMA, "turn")
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "Agent needs your answer")
        self.assertContains(response, reverse("cancel_run", args=[self.run.pk]))
        self.assertNotContains(response, "Agent response needs review")
        self.assertEqual(self.client.post(reverse("cancel_run", args=[self.run.pk])).status_code, 302)
        self.run.refresh_from_db()
        self.assertTrue(self.run.cancel_requested)

    def test_review_response_renders_markdown_without_executing_html(self):
        RunEvent.objects.create(
            run=self.run, kind="message",
            content=(
                "**Checks:**\n\n- `build-hdd.sh` passed\n\n"
                "| Measurement | Result |\n| --- | --- |\n| Frame rate | 10 fps |\n\n"
                "<script>alert(1)</script>"
            ),
        )
        create_question(self.run.pk, "Review the **results**.", TEXT_SCHEMA, "fallback")
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "<strong>Checks:</strong>", html=True)
        self.assertContains(response, "<li><code>build-hdd.sh</code> passed</li>", html=True)
        self.assertContains(response, "<th>Measurement</th>", html=True)
        self.assertContains(response, "<td>10 fps</td>", html=True)
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "<strong>results</strong>", html=True)
        self.assertContains(response, reverse("answer_agent_question", args=[self.run.questions.get().pk]))

    def test_task_question_renders_markdown(self):
        create_question(
            self.run.pk, "Choose **one**:\n\n- `Option A`\n- Option B", TEXT_SCHEMA, "turn",
        )
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "<strong>one</strong>", html=True)
        self.assertContains(response, "<li><code>Option A</code></li>", html=True)
        self.assertContains(response, "Agent needs your answer")

    def test_fallback_without_a_response_does_not_show_previous_turn(self):
        RunEvent.objects.create(run=self.run, kind="message", content="Previous turn")
        RunEvent.objects.create(run=self.run, kind="human answer", content="Previous answer")
        create_question(self.run.pk, "No recognized result", TEXT_SCHEMA, "fallback")
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, "No text response was recorded for this turn.")
        self.assertNotContains(response, "Previous turn")

    def test_unsupported_elicitation_mode_is_rejected(self):
        from ..agent import RunClient

        client = RunClient(self.run.pk)
        with self.assertRaises(RequestError):
            async_to_sync(client.create_elicitation)("Question?", object())
        self.assertIn("unsupported question mode", client.elicitation_error)
        self.assertFalse(self.run.questions.exists())

    def test_answer_and_audit_event_are_atomic(self):
        question_id = create_question(self.run.pk, "Question?", TEXT_SCHEMA, "turn")
        with patch("tasks.questions.RunEvent.objects.create", side_effect=RuntimeError("storage failure")):
            with self.assertRaisesMessage(RuntimeError, "storage failure"):
                answer_question(question_id, {"answer": "yes"})
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.PENDING)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.WAITING_ANSWER)

    def test_pending_question_blocks_completion_and_reserves_endpoint(self):
        endpoint = AcpEndpoint.objects.create(name="Endpoint", worker_id="test-12345", session_limit=1)
        register_test_presence(endpoint)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        self.run.acp_endpoint = endpoint
        self.run.save(update_fields=["acp_endpoint"])
        create_question(self.run.pk, "Question?", TEXT_SCHEMA, "turn")
        with self.assertRaises(RuntimeError):
            complete_run(self.run.pk, "end_turn")
        task = Task.objects.create(
            title="Other", request="r", stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        pending = create_run(
            task, stage=task.stage, task_version=task.version, request_snapshot="r", plan_snapshot="p",
        )
        self.assertEqual(pending.status, AgentRun.Status.PENDING)
        self.assertIsNone(pending.acp_endpoint)
        self.assertIsNone(claim_next_run())
        self.run.refresh_from_db()
        self.run.status = AgentRun.Status.INTERRUPTED
        self.run.save(update_fields=["status"])
        self.assertIsNone(claim_next_run())
        self.run.status = AgentRun.Status.ACKNOWLEDGED
        self.run.save(update_fields=["status"])
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id), (pending.pk, endpoint.pk))

    def test_deferred_report_can_precede_developer_completion(self):
        report = (
            'FLAMETHROWER_DEFERRED_TASKS\n{"tasks":[{"title":"Later","request":"Separate work"}]}'
            '\nEND_FLAMETHROWER_DEFERRED_TASKS\nFLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE'
        )
        self.assertEqual(parse_deferred_tasks(report), ([("Later", "Separate work", "related")], ""))
        self.assertTrue(developer_complete(report))

    def test_ambiguous_completed_developer_run_does_not_advance(self):
        self.task.stage = Task.Stage.DEVELOPER
        self.task.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.task.save(update_fields=["stage", "approval_state"])
        self.run.stage = Task.Stage.DEVELOPER
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["stage", "status"])
        RunEvent.objects.create(run=self.run, kind="message", content="Which database should I use?")
        continue_automatic_run(self.run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.DEVELOPER)
        self.assertIn("no explicit completion", self.task.automatic_pause_reason)
        self.assertTrue(developer_complete("Done.\nFLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"))


class CompletionOverrideTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Override", request="r", plan="p", stage=Task.Stage.DEVELOPER,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.run = AgentRun.objects.create(
            task=self.task, stage=self.task.stage, task_version=0, request_snapshot="r", plan_snapshot="p",
            status=AgentRun.Status.RUNNING,
        )
        self.question_id = create_question(self.run.pk, "Review the response", TEXT_SCHEMA, "fallback")
        self.url = reverse("override_agent_completion", args=[self.question_id])
        self.tokens = {"version": 0, "stage_version": 0}

    def test_override_records_intent_without_fabricating_answer(self):
        from ..agent import HUMAN_STAGE_OVERRIDE, wait_for_answer

        self.assertContains(self.client.get(reverse("task_detail", args=[self.task.pk])), self.url)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, self.tokens).status_code, 403)
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 302)
        question = AgentQuestion.objects.get(pk=self.question_id)
        self.assertEqual(question.outcome, AgentQuestion.Outcome.OVERRIDDEN)
        self.assertIsNone(question.answer)
        self.assertIs(async_to_sync(wait_for_answer)(self.run.pk, self.question_id), HUMAN_STAGE_OVERRIDE)
        self.assertTrue(self.run.events.filter(kind="human stage override").exists())
        self.assertFalse(self.run.events.filter(kind="human answer").exists())
        self.assertTrue(self.task.approvals.filter(content__contains="Human requested completion").exists())
        self.run.refresh_from_db()
        self.task.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)
        self.assertEqual(self.task.stage, Task.Stage.DEVELOPER)
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)

        complete_run(self.run.pk, "end_turn")
        with patch("tasks.automation.continue_automatic_task"):
            continue_automatic_run(self.run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.TESTING)

    def test_override_is_atomic_and_cancellation_still_blocks_completion(self):
        with patch("tasks.questions.RunEvent.objects.create", side_effect=RuntimeError("storage failure")):
            with self.assertRaisesMessage(RuntimeError, "storage failure"):
                override_completion(self.question_id, 0, 0)
        self.assertEqual(AgentQuestion.objects.get(pk=self.question_id).outcome, AgentQuestion.Outcome.PENDING)
        self.assertFalse(self.task.approvals.exists())
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 302)
        self.run.refresh_from_db()
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        with self.assertRaises(RuntimeError):
            complete_run(self.run.pk, "end_turn")
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.DEVELOPER)

    def test_stale_cancelled_newer_or_unresolved_requests_are_rejected(self):
        self.assertEqual(self.client.post(self.url, {"version": 1, "stage_version": 0}).status_code, 409)
        self.assertEqual(self.client.post(self.url, {"version": 0, "stage_version": 1}).status_code, 409)
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)
        self.run.cancel_requested = False
        self.run.save(update_fields=["cancel_requested"])
        permission = PermissionRequest.objects.create(run=self.run, tool_call={}, options=[])
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)
        permission.resolved = True
        permission.save(update_fields=["resolved"])
        other_id = create_question(self.run.pk, "Other question", TEXT_SCHEMA, "turn")
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)
        answer_question(other_id, {"answer": "yes"})
        self.task.work_cycle = 1
        self.task.save(update_fields=["work_cycle"])
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)
        self.task.work_cycle = 0
        self.task.save(update_fields=["work_cycle"])
        AgentRun.objects.create(
            task=self.task, stage=self.task.stage, task_version=0, request_snapshot="r", plan_snapshot="p",
        )
        self.assertEqual(self.client.post(self.url, self.tokens).status_code, 409)
        self.assertEqual(AgentQuestion.objects.get(pk=self.question_id).outcome, AgentQuestion.Outcome.PENDING)
        self.assertFalse(self.run.events.filter(kind="human stage override").exists())

    def test_project_questions_cannot_be_overridden(self):
        run = AgentRun.objects.create(
            stage=AgentRun.PROJECT, task_version=0, request_snapshot="r", plan_snapshot="", status="running",
        )
        question_id = create_question(run.pk, "Review", TEXT_SCHEMA, "fallback")
        self.assertEqual(self.client.post(reverse("override_agent_completion", args=[question_id]), self.tokens).status_code, 409)
        self.assertEqual(AgentQuestion.objects.get(pk=question_id).outcome, AgentQuestion.Outcome.PENDING)

    def test_override_does_not_supply_plan_breakdown_or_gate_decision(self):
        for stage in (Task.Stage.ARCHITECT, Task.Stage.BREAKDOWN, Task.Stage.TESTING, Task.Stage.REVIEW):
            with self.subTest(stage=stage):
                task = Task.objects.create(
                    title=stage, request="r", stage=stage,
                    kind=Task.Kind.EPIC if stage == Task.Stage.BREAKDOWN else Task.Kind.TASK,
                    approval_state=(
                        Task.ApprovalState.SCOPE_APPROVED if stage == Task.Stage.ARCHITECT
                        else Task.ApprovalState.PLAN_APPROVED
                    ),
                )
                run = AgentRun.objects.create(
                    task=task, stage=stage, task_version=0, request_snapshot="r", plan_snapshot="",
                    status=AgentRun.Status.RUNNING,
                )
                question_id = create_question(run.pk, "Review", TEXT_SCHEMA, "fallback")
                self.assertEqual(self.client.post(
                    reverse("override_agent_completion", args=[question_id]), self.tokens,
                ).status_code, 302)
                complete_run(run.pk, "end_turn")
                continue_automatic_run(run.pk)
                task.refresh_from_db()
                self.assertEqual(task.stage, stage)
                self.assertFalse(task.gate_decisions.exists())
                self.assertFalse(task.plan)
                if stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
                    self.assertIn("manual decision", task.automatic_pause_reason)


class QuestionACPServer:
    def __init__(self, mode):
        self.mode = mode
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen()
        self.socket.settimeout(10)
        self.port = self.socket.getsockname()[1]
        self.error = None
        self.answer = None
        self.prompts = []
        self.initialize = None
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def serve(self):
        try:
            conn, _ = self.socket.accept()
            with conn, conn.makefile("rwb") as stream:
                def read():
                    return json.loads(stream.readline())

                def send(data):
                    stream.write((json.dumps(data) + "\n").encode())
                    stream.flush()

                request = read()
                self.initialize = request
                send({"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": 1}})
                request = read()
                send({"jsonrpc": "2.0", "id": request["id"], "result": {"sessionId": "question-session"}})
                request = read()
                self.prompts.append(request["params"])
                prompt_id = request["id"]
                if self.mode == "prerequisite":
                    send({"jsonrpc": "2.0", "method": "session/update", "params": {
                        "sessionId": "question-session", "update": {
                            "sessionUpdate": "agent_message_chunk", "content": {
                                "type": "text",
                                "text": 'FLAMETHROWER_DEFERRED_TASKS\n{"tasks":[{"title":"Build fix",'
                                        '"request":"Unblock the tests","relationship":"prerequisite"}]}'
                                        '\nEND_FLAMETHROWER_DEFERRED_TASKS',
                            },
                        },
                    }})
                    send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})
                    request = read()
                    self.prompts.append(request["params"])
                    prompt_id = request["id"]
                if self.mode == "form":
                    send({
                        "jsonrpc": "2.0", "id": 50, "method": "elicitation/create", "params": {
                            "mode": "form", "sessionId": "question-session", "message": "Which database?",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"database": {"type": "string", "enum": ["sqlite", "postgres"]}},
                                "required": ["database"],
                            },
                        },
                    })
                    self.answer = read()
                else:
                    message = "Which database?" if self.mode in ("ambiguous", "override") else (
                        "FLAMETHROWER_QUESTION\nWhich database?\nEND_FLAMETHROWER_QUESTION"
                    )
                    send({"jsonrpc": "2.0", "method": "session/update", "params": {
                        "sessionId": "question-session", "update": {
                            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": message},
                        },
                    }})
                    send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})
                    if self.mode == "override":
                        if stream.readline():
                            raise RuntimeError("The overridden turn received another prompt.")
                        return
                    request = read()
                    self.prompts.append(request["params"])
                    prompt_id = request["id"]
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": "question-session", "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {
                            "type": "text", "text": "Done.\nFLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE",
                        },
                    },
                }})
                send({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": "end_turn"}})
        except Exception as error:
            self.error = error
        finally:
            self.socket.close()


class QuestionIntegrationTests(TransactionTestCase):
    def setUp(self):
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        patcher = patch("tasks.agent.open_worker", new=open_test_worker)
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("tasks.automation.continue_automatic_run")
    def test_form_and_turn_questions_resume_the_same_session(self, continuation):
        from ..acp import create_run
        from ..agent import question_result as original_question_result
        from ..agent_scheduler import start_scheduler, wake_scheduler

        for index, mode in enumerate(("form", "question", "ambiguous", "prerequisite", "override"), start=1):
            with self.subTest(mode=mode):
                question_ready = threading.Event()
                resume_agent = threading.Event()
                abort_agent = threading.Event()
                finished = threading.Event()
                session_closed = []

                def observe_continuation(run_id):
                    if mode == "override":
                        server.thread.join(timeout=5)
                        session_closed.append(not server.thread.is_alive())
                    finished.set()

                continuation.side_effect = observe_continuation

                @sync_to_async(thread_sensitive=True)
                def observe_question(question_id):
                    result = original_question_result.__wrapped__(question_id)
                    if result[0] == AgentQuestion.Outcome.PENDING:
                        # The shared-cache SQLite test DB rejects concurrent reads during the answer write.
                        question_ready.set()
                        if not resume_agent.wait(timeout=10) or abort_agent.is_set():
                            raise RuntimeError("Question integration test did not release the agent.")
                    return result

                server = QuestionACPServer(mode)
                server.thread.start()
                if mode == "prerequisite":
                    LinkType.objects.update_or_create(
                        name="Blocks", defaults={
                            "outward_description": "blocks", "inward_description": "is blocked by",
                            "is_dependency": True,
                        },
                    )
                endpoint = AcpEndpoint.objects.create(name=mode, worker_id=f"test-{server.port}")
                register_test_presence(endpoint)
                task = Task.objects.create(
                    title=mode, request="r", plan="p", approval_state="plan_approved", stage="developer",
                    selected_acp_endpoint=endpoint,
                )
                run = create_run(
                    task, stage="developer", task_version=0,
                    request_snapshot="r", plan_snapshot="p",
                )
                with patch("tasks.agent.question_result", new=observe_question):
                    stop, scheduler = start_scheduler()
                    worker = None
                    try:
                        self.assertTrue(question_ready.wait(timeout=10), "Agent did not wait for its question.")
                        worker = next(
                            (thread for thread in threading.enumerate() if thread.name == f"agent-run-{run.pk}"),
                            None,
                        )
                        self.assertIsNotNone(worker)
                        stop.set()
                        wake_scheduler()
                        scheduler.join(timeout=10)
                        self.assertFalse(scheduler.is_alive())
                        run.refresh_from_db()
                        self.assertEqual(run.status, AgentRun.Status.WAITING_ANSWER)
                        question = AgentQuestion.objects.get(run=run, outcome="pending")
                        if mode == "ambiguous":
                            self.assertIn("Review the run activity", question.message)
                        if mode == "prerequisite":
                            self.assertFalse(run.deferred_tasks.exists())
                            self.assertIn("Stop the dependent task", server.prompts[1]["prompt"][0]["text"])
                        if mode == "override":
                            self.assertEqual(self.client.post(
                                reverse("override_agent_completion", args=[question.pk]),
                                {"version": task.version, "stage_version": task.stage_version},
                            ).status_code, 302)
                        else:
                            value = {"answer-database": "postgres"} if mode == "form" else {"answer-answer": "Use PostgreSQL"}
                            self.assertEqual(self.client.post(reverse("answer_agent_question", args=[question.pk]), value).status_code, 302)
                        resume_agent.set()
                        self.assertTrue(finished.wait(timeout=10), "Agent did not finish its run.")
                        worker.join(timeout=10)
                        self.assertFalse(worker.is_alive())
                        run.refresh_from_db()
                        self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
                        server.thread.join(timeout=5)
                        self.assertFalse(server.thread.is_alive())
                        self.assertIsNone(server.error)
                        self.assertIn("elicitation", server.initialize["params"]["clientCapabilities"])
                        if mode == "override":
                            self.assertEqual(len(server.prompts), 1)
                            self.assertEqual(session_closed, [True])
                            self.assertEqual(AgentQuestion.objects.get(pk=question.pk).outcome, AgentQuestion.Outcome.OVERRIDDEN)
                        elif mode == "form":
                            self.assertEqual(server.answer["result"], {"action": "accept", "content": {"database": "postgres"}})
                            self.assertEqual(len(server.prompts), 1)
                        else:
                            self.assertEqual(len(server.prompts), 3 if mode == "prerequisite" else 2)
                            self.assertEqual(server.prompts[-1]["sessionId"], "question-session")
                            self.assertIn("Use PostgreSQL", server.prompts[-1]["prompt"][0]["text"])
                        self.assertEqual(continuation.call_count, index)
                        continuation.assert_called_with(run.pk)
                    finally:
                        abort_agent.set()
                        resume_agent.set()
                        stop.set()
                        wake_scheduler()
                        scheduler.join(timeout=10)
                        if worker is None:
                            worker = next(
                                (thread for thread in threading.enumerate() if thread.name == f"agent-run-{run.pk}"),
                                None,
                            )
                        if worker:
                            worker.join(timeout=10)
                        server.socket.close()
                        server.thread.join(timeout=10)
        self.assertEqual(continuation.call_count, 5)
