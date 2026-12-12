from acp.exceptions import RequestError
from acp.schema import NewSessionResponse
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from .fake_worker import register_test_presence
from ..acp import create_run
from ..agent import run_agent, save_event
from ..agent_scheduler import claim_next_run, recover_interrupted_runs
from ..models import AcpEndpoint, AgentQuestion, AgentRun, Task
from ..questions import TEXT_SCHEMA, create_question


class SessionInterruptionTests(TransactionTestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test.session", session_limit=1)
        register_test_presence(self.endpoint)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        self.task = Task.objects.create(
            title="A task", request="r", stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.run = create_run(
            self.task, stage=self.task.stage, task_version=self.task.version, work_cycle=self.task.work_cycle,
            request_snapshot="r", plan_snapshot="p",
        )
        self.run = claim_next_run()
        self.connection = MagicMock()
        self.connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(
                session_capabilities=SimpleNamespace(title=None),
            ),
        ))
        self.connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="session-1"))
        self.connection.set_session_title = AsyncMock(return_value=SimpleNamespace(title="normalized title"))
        self.connection.close = AsyncMock()
        self.connection.cancel = AsyncMock()
        self.connection.prompt = AsyncMock(side_effect=self.finish_prompt)
        self.writer = MagicMock()
        self.writer.wait_closed = AsyncMock()

    async def finish_prompt(self, **kwargs):
        await save_event(
            self.run.pk, "message",
            "Done.\nFLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE",
        )
        return SimpleNamespace(stop_reason="end_turn", usage=None)

    def execute(self):
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), self.writer))), \
                patch("tasks.agent.connect_worker", return_value=self.connection):
            async_to_sync(run_agent)(
                self.run.pk, self.run.initial_prompt, self.endpoint.pk, self.run.stage,
            )
        self.run.refresh_from_db()

    def test_title_uses_task_id_phase_and_records_normalized_response(self):
        self.connection.initialize.return_value.agent_capabilities.session_capabilities.title = SimpleNamespace()
        self.execute()
        self.connection.set_session_title.assert_awaited_once_with(
            "session-1", f"[{self.task.pk}:developer] A task",
        )
        self.assertTrue(self.run.events.filter(content="ACP session title: normalized title").exists())
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)

    def test_unsupported_or_rejected_title_does_not_prevent_prompt(self):
        for supported in (False, True):
            with self.subTest(supported=supported):
                AgentRun.objects.filter(pk=self.run.pk).update(status=AgentRun.Status.RUNNING)
                self.connection.initialize.return_value.agent_capabilities.session_capabilities.title = (
                    SimpleNamespace() if supported else None
                )
                self.connection.set_session_title.reset_mock()
                self.connection.set_session_title.side_effect = RequestError.invalid_params()
                self.execute()
                if supported:
                    self.connection.set_session_title.assert_awaited_once()
                    self.assertTrue(self.run.events.filter(content__contains="title could not be set").exists())
                else:
                    self.connection.set_session_title.assert_not_awaited()
                    self.assertTrue(self.run.events.filter(content__contains="title not set").exists())
                self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)

    def test_null_agent_capabilities_do_not_prevent_new_session(self):
        self.connection.initialize.return_value.agent_capabilities = None
        self.execute()
        self.connection.set_session_title.assert_not_awaited()
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)

    def test_restart_interrupts_running_turn_and_cancels_pending_questions(self):
        question_id = create_question(self.run.pk, "Old question?", TEXT_SCHEMA, "turn")

        recover_interrupted_runs()

        self.run.refresh_from_db()
        self.task.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.INTERRUPTED)
        self.assertEqual(
            AgentQuestion.objects.get(pk=question_id).outcome,
            AgentQuestion.Outcome.CANCELLED,
        )
        self.assertNotEqual(self.task.automatic_pause_reason, "")
        self.assertIsNone(claim_next_run())

    def test_interrupted_run_requires_manual_acknowledgement_before_new_work(self):
        recover_interrupted_runs()
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.INTERRUPTED)
        self.assertFalse(self.run.events.filter(kind="human answer").exists())
        self.assertEqual(self.client.post(reverse("start_run", args=[self.task.pk]), {
            "version": self.task.version, "stage_version": self.task.stage_version,
        }).status_code, 409)
        self.assertEqual(self.client.post(reverse("acknowledge_run", args=[self.run.pk])).status_code, 302)
