import aio_pika
import asyncio
import json
import os
import unittest
import uuid
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from unittest.mock import AsyncMock, Mock, patch

from flamethrower import permission_judge
from tasks.models import AcpEndpoint, AgentRun, PermissionRequest, RepositorySettings, Task


def decision(value=True, probability=0.99):
    return {
        "type": "decision.result",
        "model": "example-decisions",
        "answer": {"kind": "boolean", "value": value, "probability": probability},
    }


class DecisionTests(unittest.TestCase):
    def test_judge_enabled_by_default_and_can_be_disabled(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(permission_judge.enabled())
        with patch.dict(os.environ, {"FLAMETHROWER_PERMISSION_JUDGE": "0"}):
            self.assertFalse(permission_judge.enabled())
        with patch.dict(os.environ, {"FLAMETHROWER_PERMISSION_JUDGE": "1"}):
            self.assertTrue(permission_judge.enabled())
        with patch.dict(os.environ, {"FLAMETHROWER_PERMISSION_JUDGE": "false"}):
            with self.assertRaises(ValueError):
                permission_judge.enabled()

    def test_only_high_confidence_boolean_approval_is_accepted(self):
        self.assertTrue(permission_judge.valid_decision(decision()))
        for value in (
                decision(False, 1),
                decision(True, 0.989),
                decision(True, True),
                decision(True, float("nan")),
                decision(True, 2),
                {"type": "decision.result", "answer": {"kind": "boolean", "value": True, "probability": 1}},
                {},
                None,
        ):
            with self.subTest(value=value):
                self.assertFalse(permission_judge.valid_decision(value))


class JudgePermissionTests(TransactionTestCase):
    def setUp(self):
        self.settings, _ = RepositorySettings.objects.get_or_create(pk=1)
        endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="judge-test")
        task = Task.objects.create(title="Task", request="Work")
        self.run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, stage=Task.Stage.DEVELOPER,
            task_version=task.version, request_snapshot="Work", plan_snapshot="", status=AgentRun.Status.RUNNING,
        )
        self.option = {"optionId": "allow", "kind": "allow_once"}

    def test_acp_page_shows_effective_environment_setting_without_toggle(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), override_settings(PERMISSION_JUDGE_ENABLED=enabled):
                response = self.client.get(reverse("permission_settings"))
                self.assertContains(response, f'Currently {"enabled" if enabled else "disabled"}.')
                self.assertNotContains(response, 'name="enabled" value="true"')

    def test_approval_is_audited_and_rechecks_enabled_and_active_run(self):
        from tasks.agent import record_judge_approval

        record = async_to_sync(record_judge_approval)
        details = {"kind": "execute", "rawInput": {"command": "git status"}}
        with override_settings(PERMISSION_JUDGE_ENABLED=False):
            self.assertIsNone(record(self.run.pk, details, [self.option], self.option, decision()))
        with override_settings(PERMISSION_JUDGE_ENABLED=True):
            self.assertIsNone(record(self.run.pk, details, [self.option], self.option, decision(True, 0.9)))
            AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=True)
            self.assertIsNone(record(self.run.pk, details, [self.option], self.option, decision()))
            AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False)
            self.assertEqual(record(self.run.pk, details, [self.option], self.option, decision()), "allow")
        self.assertTrue(PermissionRequest.objects.get(run=self.run).resolved)
        event = json.loads(self.run.events.get(kind="permission decision").content)
        self.assertEqual((event["origin"], event["model"], event["probability"]),
                         ("permission_judge", "example-decisions", 0.99))

    def test_uncertain_decision_falls_back_to_manual_permission(self):
        from tasks.agent import RunClient

        client = RunClient(self.run.pk)
        call = Mock(tool_call_id="call-1")
        call.model_dump.return_value = {"kind": "execute", "rawInput": {"command": "git status"}}
        option = Mock(kind="allow_once")
        option.model_dump.return_value = self.option
        with (
            patch("tasks.agent.auto_approve_safe_operation", new_callable=AsyncMock, return_value=None),
            patch("tasks.agent.permission_judge_enabled", new_callable=AsyncMock, return_value=True),
            patch("flamethrower.permission_judge.ask_worker", new_callable=AsyncMock, return_value=None),
            patch("tasks.agent.create_permission", new_callable=AsyncMock, return_value=123) as create,
            patch("tasks.agent.permission_result", new_callable=AsyncMock, return_value=(True, "allow")),
            patch("tasks.agent.resume_after_permission", new_callable=AsyncMock),
            patch("tasks.agent.is_cancelled", new_callable=AsyncMock, return_value=False),
            patch("tasks.agent.save_event", new_callable=AsyncMock),
        ):
            result = async_to_sync(client.request_permission)("session", call, [option])
        self.assertEqual(result.outcome.option_id, "allow")
        create.assert_awaited_once()

    def test_judge_approval_and_changed_request(self):
        from tasks.agent import RunClient

        for changed in (False, True):
            with self.subTest(changed=changed):
                client = RunClient(self.run.pk)
                client.tool_calls["call-1"] = {"kind": "edit", "rawInput": {"path": "first"}}
                call = Mock(tool_call_id="call-1")
                call.model_dump.return_value = {"kind": "edit", "rawInput": {"path": "first"}}
                option = Mock(kind="allow_once")
                option.model_dump.return_value = self.option

                async def judge(details):
                    if changed:
                        client.tool_calls["call-1"]["rawInput"]["path"] = "changed"
                    return decision()

                with (
                    patch("tasks.agent.permission_judge_enabled", new_callable=AsyncMock, return_value=True),
                    patch("flamethrower.permission_judge.ask_worker", side_effect=judge),
                    patch("tasks.agent.record_judge_approval", new_callable=AsyncMock, return_value="allow") as record,
                    patch("tasks.agent.create_permission", new_callable=AsyncMock, return_value=123) as create,
                    patch("tasks.agent.permission_result", new_callable=AsyncMock, return_value=(True, "allow")),
                    patch("tasks.agent.resume_after_permission", new_callable=AsyncMock),
                    patch("tasks.agent.is_cancelled", new_callable=AsyncMock, return_value=False),
                    patch("tasks.agent.save_event", new_callable=AsyncMock),
                ):
                    result = async_to_sync(client.request_permission)("session", call, [option])
                self.assertEqual(result.outcome.option_id, "allow")
                self.assertEqual(record.await_count, 0 if changed else 1)
                self.assertEqual(create.await_count, 1 if changed else 0)


@unittest.skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "No test RabbitMQ URL configured")
class JudgeBrokerTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_queue_response_and_dead_letter(self):
        suffix = uuid.uuid4().hex
        queue = f"ft-judge-test-{suffix}"
        dead = f"ft-judge-dead-test-{suffix}"
        url = os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"]
        connection = await aio_pika.connect(url)
        channel = await connection.channel()
        with (
            patch.dict(os.environ, {"FLAMETHROWER_RABBITMQ_URL": url}),
            patch.object(permission_judge, "QUEUE", queue),
            patch.object(permission_judge, "DEAD_QUEUE", dead),
            patch.object(permission_judge, "DEAD_EXCHANGE", dead),
            patch.object(permission_judge, "run_decision", new_callable=AsyncMock, return_value=decision()),
        ):
            workers = [asyncio.create_task(permission_judge.consume_judgments(channel)) for _ in range(2)]
            try:
                await permission_judge.declare_queues(channel)
                result = await permission_judge.ask_worker({"kind": "read", "rawInput": {"path": "example"}})
                self.assertEqual(result, decision())
                self.assertEqual(permission_judge.run_decision.await_count, 1)
                await channel.default_exchange.publish(aio_pika.Message(body=b"invalid"), routing_key=queue)
                dead_queue = await channel.get_queue(dead)
                message = await dead_queue.get(timeout=5)
                self.assertEqual(message.body, b"invalid")
                await message.ack()
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                with patch.object(permission_judge, "TIMEOUT", 0.2):
                    self.assertIsNone(await permission_judge.ask_worker({"kind": "read", "rawInput": {"path": "example"}}))
                await asyncio.sleep(0.3)
                expired = await dead_queue.get(timeout=5)
                self.assertEqual(json.loads(expired.body)["rawInput"]["path"], "example")
                await expired.ack()
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await channel.queue_delete(queue, if_unused=False, if_empty=False)
                await channel.queue_delete(dead, if_unused=False, if_empty=False)
                await channel.exchange_delete(dead, if_unused=False)
                await connection.close()
