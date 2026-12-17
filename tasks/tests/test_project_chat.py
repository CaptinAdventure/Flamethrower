import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from threading import Barrier
from unittest.mock import patch

from ..acp import create_project_run
from ..chat_history import MAX_HISTORY_BYTES, RECENT_TURNS
from ..models import AcpEndpoint, AgentQuestion, AgentRun, ProjectChatSession, ProjectChatTurn, RunEvent
from ..rabbit_gateway import conversation_request


class ProjectChatApiTests(TestCase):
    def setUp(self):
        AcpEndpoint.objects.create(name="Project chat ACP", worker_id="project-chat-test")

    def post_json(self, url, data, **headers):
        return self.client.post(url, data=json.dumps(data), content_type="application/json", **headers)

    def create_session(self, title="Project chat"):
        response = self.post_json(reverse("project_chat_sessions"), {"title": title})
        self.assertEqual(response.status_code, 201)
        return response.json()["session"]

    def submit_turn(self, session_id, message, key="turn-1"):
        return self.post_json(
            reverse("project_chat_turns", args=[session_id]),
            {"message": message},
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_create_list_reopen_and_idempotent_ordered_turns(self):
        first = self.create_session()
        second = self.create_session("Another chat")

        listing = self.client.get(reverse("project_chat_sessions")).json()["sessions"]
        self.assertEqual({item["id"] for item in listing}, {first["id"], second["id"]})
        self.assertEqual(self.client.get(reverse("project_chat_session", args=[first["id"]])).json()["turns"], [])

        created = self.submit_turn(first["id"], "First question")
        self.assertEqual(created.status_code, 201)
        turn = created.json()["turn"]
        run = AgentRun.objects.get(pk=turn["run_id"])
        self.assertEqual(run.request_snapshot, "First question")
        self.assertEqual(run.project_mode, AgentRun.ProjectMode.CHAT)
        self.assertFalse(run.brave_mode)
        self.assertEqual(ProjectChatTurn.objects.get(pk=turn["id"]).run_id, run.pk)

        retry = self.submit_turn(first["id"], "First question")
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json()["replayed"])
        self.assertEqual(AgentRun.objects.filter(stage=AgentRun.PROJECT).count(), 1)

        self.assertEqual(self.submit_turn(first["id"], "Different retry").status_code, 409)
        self.assertEqual(self.submit_turn(first["id"], "Next question", "turn-2").status_code, 409)
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)

        next_turn = self.submit_turn(first["id"], "Next question", "turn-2")
        self.assertEqual(next_turn.status_code, 201)
        RunEvent.objects.create(run_id=turn["run_id"], kind="message", content="Completed response")

        reopened = self.client.get(reverse("project_chat_session", args=[first["id"]])).json()
        self.assertEqual([item["sequence"] for item in reopened["turns"]], [1, 2])
        self.assertEqual(reopened["turns"][0]["assistant_messages"], ["Completed response"])
        self.assertEqual(reopened["turns"][0]["user_message"], "First question")
        self.assertEqual(ProjectChatTurn.objects.filter(session_id=second["id"]).count(), 0)

    def test_delete_requires_retention_confirmation_and_retains_run_history(self):
        session = self.create_session()
        posted = self.submit_turn(session["id"], "Keep this history")
        turn = posted.json()["turn"]
        run = AgentRun.objects.get(pk=turn["run_id"])
        audit = RunEvent.objects.create(
            run=run, kind="project task change",
            content=json.dumps({"operation": "update_task", "input": {"title": "Changed"}, "result": {"id": 9, "title": "Changed"}}),
        )
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)
        url = reverse("project_chat_session", args=[session["id"]])
        run_url = reverse("project_run_detail", args=[run.pk])
        history = self.client.get(run_url)
        self.assertContains(history, "Project chat turn")
        self.assertContains(history, f'{reverse("project_runs")}?chat={session["id"]}')

        confirmation = self.client.delete(url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(confirmation.status_code, 409)
        self.assertIn("not privacy erasure", confirmation.json()["retention_notice"])
        self.assertIsNone(ProjectChatSession.objects.get(pk=session["id"]).deleted_at)

        deleted = self.client.delete(
            url, data=json.dumps({"confirm_retention": True}), content_type="application/json",
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get(reverse("project_chat_sessions")).json()["sessions"], [])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(ProjectChatTurn.objects.get(pk=turn["id"]).user_message, "Keep this history")
        self.assertTrue(AgentRun.objects.filter(pk=run.pk).exists())
        self.assertTrue(RunEvent.objects.filter(pk=audit.pk).exists())
        self.assertNotContains(self.client.get(run_url), "Back to chat session")

    def test_active_and_unacknowledged_interrupted_turns_block_delete_and_next_turn(self):
        session = self.create_session()
        turn = self.submit_turn(session["id"], "First").json()["turn"]
        url = reverse("project_chat_session", args=[session["id"]])
        confirm = json.dumps({"confirm_retention": True})

        self.assertEqual(self.client.delete(url, data=confirm, content_type="application/json").status_code, 409)
        self.assertEqual(self.submit_turn(session["id"], "Second", "turn-2").status_code, 409)

        AgentRun.objects.filter(pk=turn["run_id"]).update(status=AgentRun.Status.INTERRUPTED)
        self.assertEqual(self.client.delete(url, data=confirm, content_type="application/json").status_code, 409)
        self.assertEqual(self.submit_turn(session["id"], "Second", "turn-2").status_code, 409)

        AgentRun.objects.filter(pk=turn["run_id"]).update(status=AgentRun.Status.ACKNOWLEDGED)
        self.assertEqual(self.submit_turn(session["id"], "Second", "turn-2").status_code, 201)

    def test_session_and_message_validation(self):
        self.assertEqual(self.post_json(reverse("project_chat_sessions"), {"title": " "}).status_code, 400)
        session = self.create_session()
        self.assertEqual(self.post_json(
            reverse("project_chat_turns", args=[session["id"]]), {"message": "Question"},
        ).status_code, 400)
        self.assertEqual(self.submit_turn(session["id"], " ").status_code, 400)
        self.assertEqual(self.submit_turn(session["id"], "\ud800").status_code, 400)
        self.assertFalse(AgentRun.objects.exists())

    def test_turn_settings_require_confirmation_and_advertised_model(self):
        endpoint = AcpEndpoint.objects.get(worker_id="project-chat-test")
        endpoint.available_models = [{"id": "provider:model", "name": "Model"}]
        endpoint.save(update_fields=["available_models"])
        session = self.create_session()
        url = reverse("project_chat_turns", args=[session["id"]])
        options = {"message": "Hello", "brave_mode": True, "model_id": "provider:model", "endpoint_id": endpoint.pk}
        self.assertEqual(self.post_json(url, options, HTTP_IDEMPOTENCY_KEY="test").status_code, 400)
        options["confirm_brave_mode"] = True
        self.assertEqual(self.post_json(url, {**options, "model_id": "unknown"}, HTTP_IDEMPOTENCY_KEY="test").status_code, 400)
        response = self.post_json(url, options, HTTP_IDEMPOTENCY_KEY="test")
        self.assertEqual(response.status_code, 201)
        run = AgentRun.objects.get(pk=response.json()["turn"]["run_id"])
        self.assertEqual((run.acp_endpoint_id, run.model_id, run.brave_mode), (endpoint.pk, "provider:model", True))
        self.assertIsNone(run.default_models_snapshot)
        self.assertTrue(run.events.filter(kind="human brave mode").exists())

    def test_reopened_transcript_includes_answered_questions_and_run_error(self):
        session = self.create_session()
        turn = self.submit_turn(session["id"], "Question").json()["turn"]
        run = AgentRun.objects.get(pk=turn["run_id"])
        before = RunEvent.objects.create(run=run, kind="message", content="Before")
        question = AgentQuestion.objects.create(
            run=run, message="Which?", schema={}, source="acp",
            outcome=AgentQuestion.Outcome.ANSWERED, answer={"choice": "A"},
        )
        after = RunEvent.objects.create(run=run, kind="message", content="After")
        now = timezone.now()
        RunEvent.objects.filter(pk=before.pk).update(created_at=now)
        AgentQuestion.objects.filter(pk=question.pk).update(
            created_at=now + timedelta(seconds=1), answered_at=now + timedelta(seconds=2),
        )
        RunEvent.objects.filter(pk=after.pk).update(created_at=now + timedelta(seconds=3))
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.INTERRUPTED, error="Provider context limit")

        restored = self.client.get(reverse("project_chat_session", args=[session["id"]])).json()["turns"][0]
        self.assertEqual(restored["error"], "Provider context limit")
        self.assertEqual(restored["transcript"], [
            {"kind": "message", "content": "Before"},
            {"kind": "question", "content": question.message},
            {"kind": "answer", "content": {"choice": "A"}},
            {"kind": "message", "content": "After"},
        ])
        self.assertEqual(restored["rendered_transcript"][1]["html"], "<p>Which?</p>\n")

    def test_streamed_markdown_is_combined_and_rendered_without_html_or_images(self):
        session = self.create_session()
        turn = self.submit_turn(session["id"], "Question").json()["turn"]
        RunEvent.objects.create(run_id=turn["run_id"], kind="message", content="FLAMETHROWER_CHAT_ANSWER\n**bo")
        RunEvent.objects.create(
            run_id=turn["run_id"], kind="message",
            content='ld**\n\n<script>alert(1)</script>\n\n![remote](https://example.com/image.png)\n\n[bad](javascript:alert(1))',
        )
        data = self.client.get(reverse("project_chat_session", args=[session["id"]])).json()["turns"][0]
        self.assertEqual(len(data["transcript"]), 2)
        rendered = data["rendered_transcript"][0]
        self.assertIn("<strong>bold</strong>", rendered["html"])
        self.assertIn("&lt;script&gt;", rendered["html"])
        self.assertNotIn("<script>", rendered["html"])
        self.assertNotIn("<img", rendered["html"])
        self.assertNotIn('href="javascript:', rendered["html"])
        self.assertNotIn("FLAMETHROWER", rendered["html"])

    def test_context_is_ordered_snapshotted_and_marks_interrupted_output_unverified(self):
        session = self.create_session()
        first = self.submit_turn(session["id"], "First").json()["turn"]
        first_run = AgentRun.objects.get(pk=first["run_id"])
        AgentQuestion.objects.create(
            run=first_run, message="Which?", schema={}, source="acp",
            outcome=AgentQuestion.Outcome.ANSWERED, answer={"choice": "A"},
        )
        AgentQuestion.objects.create(
            run=first_run, message="Not answered", schema={}, source="acp",
            outcome=AgentQuestion.Outcome.CANCELLED,
        )
        RunEvent.objects.create(run=first_run, kind="message", content="Intermediate update.\n")
        RunEvent.objects.create(run=first_run, kind="tool", content="{}")
        RunEvent.objects.create(run=first_run, kind="message", content="Before.\nFLAMETHROWER_CHAT_")
        RunEvent.objects.create(run=first_run, kind="thought", content="Private thought")
        RunEvent.objects.create(run=first_run, kind="message", content="ANSWER\nFinal\nEND_FLAMETHROWER_CHAT_ANSWER")
        RunEvent.objects.create(run=first_run, kind="status", content="Done")
        AgentRun.objects.filter(pk=first_run.pk).update(status=AgentRun.Status.COMPLETED)
        second = self.submit_turn(session["id"], "Second", "turn-2").json()["turn"]
        second_run = AgentRun.objects.get(pk=second["run_id"])
        RunEvent.objects.create(run=second_run, kind="message", content="Partial result")
        AgentRun.objects.filter(pk=second_run.pk).update(status=AgentRun.Status.ACKNOWLEDGED)

        third = self.submit_turn(session["id"], "Third", "turn-3").json()["turn"]
        third_run = AgentRun.objects.get(pk=third["run_id"])
        snapshot = json.loads(third_run.context_snapshot)
        self.assertEqual(snapshot["omitted_turns"], 0)
        history = snapshot["recent_turns"]
        self.assertEqual([item["user"] for item in history], ["First", "Second"])
        self.assertEqual(history[0]["assistant"], "Before.\n\nFinal")
        self.assertEqual(history[0]["answered_questions"], [{"question": "Which?", "answer": {"choice": "A"}}])
        self.assertEqual(history[1]["unverified_interrupted_output"], "Partial result")
        AgentRun.objects.filter(pk=third_run.pk).update(status=AgentRun.Status.RUNNING)
        for field, expected in (
                ("assistant", (
                        "Intermediate update.\nBefore.\nFLAMETHROWER_CHAT_ANSWER\nFinal\nEND_FLAMETHROWER_CHAT_ANSWER"
                )),
                ("answered_questions", json.dumps(history[0]["answered_questions"])),
        ):
            status, full = conversation_request(third_run.pk, {
                "method": "GET", "endpoint": f"/api/chat/history/{first_run.pk}/?field={field}", "payload": None,
            })
            self.assertEqual(status, 200)
            self.assertEqual(full["content"], expected)
        self.assertIn("interrupted output is unverified", third_run.initial_prompt)
        self.assertNotIn("Private thought", third_run.initial_prompt)
        original_prompt = third_run.initial_prompt
        RunEvent.objects.create(run=first_run, kind="message", content="Later event")
        third_run.refresh_from_db()
        self.assertEqual(third_run.initial_prompt, original_prompt)
        self.assertNotIn("Second", second_run.initial_prompt.split("PRIOR CONVERSATION", 1)[1].split("CURRENT USER MESSAGE", 1)[0])

    def test_oversized_context_rejected_without_creating_a_turn(self):
        session = self.create_session()
        first = self.submit_turn(session["id"], "First").json()["turn"]
        AgentRun.objects.filter(pk=first["run_id"]).update(status=AgentRun.Status.ACKNOWLEDGED)
        RunEvent.objects.create(run_id=first["run_id"], kind="message", content="x" * 5000)
        with patch("tasks.acp.MAX_CHAT_PROMPT_BYTES", 4096):
            response = self.submit_turn(session["id"], "Next", "turn-2")
        self.assertEqual(response.status_code, 400)
        self.assertIn("context exceeds", response.json()["error"])
        self.assertEqual(ProjectChatTurn.objects.filter(session_id=session["id"]).count(), 1)
        self.assertEqual(AgentRun.objects.count(), 1)

    def test_prompt_limit_measures_utf8_bytes_at_boundary(self):
        run = create_project_run("Question \U0001f600", mode=AgentRun.ProjectMode.CHAT, context_snapshot="[]")
        size = len(run.initial_prompt.encode("utf-8"))
        with patch("tasks.acp.MAX_CHAT_PROMPT_BYTES", size):
            create_project_run("Question \U0001f600", mode=AgentRun.ProjectMode.CHAT, context_snapshot="[]")
        with patch("tasks.acp.MAX_CHAT_PROMPT_BYTES", size - 1):
            with self.assertRaisesMessage(ValueError, "context exceeds"):
                create_project_run("Question \U0001f600", mode=AgentRun.ProjectMode.CHAT, context_snapshot="[]")
        self.assertEqual(AgentRun.objects.count(), 2)

    def test_existing_inquiry_mode_turns_are_replayed(self):
        session = self.create_session()
        first = self.submit_turn(session["id"], "Earlier").json()["turn"]
        AgentRun.objects.filter(pk=first["run_id"]).update(
            status=AgentRun.Status.COMPLETED, project_mode=AgentRun.ProjectMode.INQUIRY,
        )
        RunEvent.objects.create(
            run_id=first["run_id"], kind="message",
            content="FLAMETHROWER_PROJECT_ANSWER\nEarlier answer\nEND_FLAMETHROWER_PROJECT_ANSWER",
        )
        next_turn = self.submit_turn(session["id"], "Next", "turn-2").json()["turn"]
        run = AgentRun.objects.get(pk=next_turn["run_id"])
        self.assertEqual(json.loads(run.context_snapshot)["recent_turns"][0]["assistant"], "Earlier answer")

    def test_recent_context_is_bounded_and_older_turns_are_readable_only_in_their_session(self):
        session = self.create_session()
        runs = []
        for index in range(RECENT_TURNS + 2):
            turn = self.submit_turn(session["id"], f"Question {index}", f"turn-{index}").json()["turn"]
            runs.append(turn["run_id"])
            AgentRun.objects.filter(pk=turn["run_id"]).update(status=AgentRun.Status.COMPLETED)
        current = self.submit_turn(session["id"], "Current", "current").json()["turn"]["run_id"]
        snapshot = json.loads(AgentRun.objects.get(pk=current).context_snapshot)
        self.assertEqual(snapshot["turn_count"], len(runs))
        self.assertEqual(snapshot["omitted_turns"], 2)
        self.assertEqual([item["run_id"] for item in snapshot["recent_turns"]], runs[-RECENT_TURNS:])

        def read(endpoint):
            return conversation_request(current, {"method": "GET", "endpoint": endpoint, "payload": None})

        AgentRun.objects.filter(pk=current).update(status=AgentRun.Status.RUNNING)
        status, index = read("/api/chat/history/?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["run_id"] for item in index["results"]], runs[-2:][::-1])
        self.assertTrue(index["has_more"])
        status, page = read("/api/chat/history/?limit=2&offset=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["run_id"] for item in page["results"]], runs[-4:-2][::-1])
        status, old = read(f"/api/chat/history/{runs[0]}/?field=user&offset=2&limit=3")
        self.assertEqual(status, 200)
        self.assertEqual(old["content"], "est")
        self.assertTrue(old["has_more"])

        foreign = self.create_session()
        foreign_run = self.submit_turn(foreign["id"], "Private other session", "foreign").json()["turn"]["run_id"]
        for run_id in (current, foreign_run):
            self.assertEqual(read(f"/api/chat/history/{run_id}/?field=user")[0], 404)
        self.assertEqual(read(f"/api/chat/history/{runs[0]}/?field=initial_prompt")[0], 400)
        self.assertEqual(read("/api/chat/history/?offset=-1")[0], 400)
        ordinary = create_project_run("No chat session")
        AgentRun.objects.filter(pk=ordinary.pk).update(status=AgentRun.Status.RUNNING)
        self.assertEqual(conversation_request(ordinary.pk, {
            "method": "GET", "endpoint": "/api/chat/history/", "payload": None,
        })[0], 403)
        AgentRun.objects.filter(pk=current).update(cancel_requested=True)
        self.assertEqual(read("/api/chat/history/")[0], 403)

    def test_oversized_turn_is_omitted_explicitly_but_full_unicode_output_can_be_paged(self):
        session = self.create_session()
        first = self.submit_turn(session["id"], "First").json()["turn"]["run_id"]
        text = "\U0001f600" * MAX_HISTORY_BYTES
        RunEvent.objects.create(run_id=first, kind="message", content=text)
        AgentRun.objects.filter(pk=first).update(status=AgentRun.Status.ACKNOWLEDGED)
        current = self.submit_turn(session["id"], "Next", "next").json()["turn"]["run_id"]
        run = AgentRun.objects.get(pk=current)
        self.assertLessEqual(len(run.context_snapshot.encode("utf-8")), MAX_HISTORY_BYTES)
        self.assertEqual(json.loads(run.context_snapshot), {
            "turn_count": 1, "omitted_turns": 1, "recent_turns": [],
        })
        self.assertIn("History may be incomplete", run.initial_prompt)
        AgentRun.objects.filter(pk=current).update(status=AgentRun.Status.RUNNING)
        status, page = conversation_request(current, {
            "method": "GET",
            "endpoint": f"/api/chat/history/{first}/?field=unverified_interrupted_output&offset=4&limit=7",
            "payload": None,
        })
        self.assertEqual(status, 200)
        self.assertEqual(page["content"], text[4:11])
        self.assertTrue(page["has_more"])


class ProjectChatConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_submissions_create_only_one_active_turn(self):
        AcpEndpoint.objects.create(name="Concurrent chat ACP", worker_id="concurrent-chat-test")
        session = ProjectChatSession.objects.create(title="Concurrent chat")
        barrier = Barrier(2)

        def submit(message, key):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return Client().post(
                    reverse("project_chat_turns", args=[session.pk]),
                    data=json.dumps({"message": message}),
                    content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY=key,
                ).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(
                lambda values: submit(*values),
                (("First concurrent request", "first"), ("Second concurrent request", "second")),
            ))

        self.assertCountEqual(responses, [201, 409])
        self.assertEqual(ProjectChatTurn.objects.filter(session=session).count(), 1)
        self.assertEqual(AgentRun.objects.filter(stage=AgentRun.PROJECT).count(), 1)
