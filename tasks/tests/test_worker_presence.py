import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.request
from contextlib import closing
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase, TestCase as UnitTestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from flamethrower.presence_protocol import MAX_BODY, TIMEOUT, decode_heartbeat, publish_heartbeats
from flamethrower.rabbit_presence import _consume, _listen, _record, _healthy, discovery_available, start_presence_listener
from flamethrower.rabbit_worker import run_worker
from tasks.models import AcpEndpoint, AgentRun, WorkerPresence


class PresenceProtocolTests(UnitTestCase):
    def test_strict_schema(self):
        valid = {"worker_id": "worker-1", "instance_id": str(uuid.uuid4()), "version": 1}
        self.assertEqual(decode_heartbeat(json.dumps(valid).encode()), valid)
        invalid = [
            b"x" * (MAX_BODY + 1), b"{", b'{"version":1,"version":1}',
            json.dumps({**valid, "worker_id": "../bad"}).encode(),
            json.dumps({**valid, "worker_id": "x" * 65}).encode(),
            json.dumps({**valid, "version": True}).encode(),
            json.dumps({**valid, "instance_id": "invalid"}).encode(),
            json.dumps({**valid, "hostname": "private"}).encode(),
        ]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(ValueError):
                decode_heartbeat(body)


class HeartbeatTests(IsolatedAsyncioTestCase):
    async def test_publishes_immediately_and_refreshes(self):
        exchange = AsyncMock()
        instance = str(uuid.uuid4())
        with patch("flamethrower.presence_protocol.asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError])):
            with self.assertRaises(asyncio.CancelledError):
                await publish_heartbeats(exchange, "worker-1", instance)
        self.assertEqual(exchange.publish.await_count, 2)
        for call in exchange.publish.await_args_list:
            message = call.args[0]
            self.assertEqual(decode_heartbeat(message.body), {
                "worker_id": "worker-1", "instance_id": instance, "version": 1,
            })
            self.assertEqual(message.expiration, timedelta(seconds=TIMEOUT))

    async def test_consumer_rejects_expired_malformed_and_future_messages(self):
        body = json.dumps({"worker_id": "worker", "instance_id": str(uuid.uuid4()), "version": 1}).encode()
        now = timezone.now()
        class Message:
            def __init__(self, value, timestamp):
                self.body, self.timestamp = value, timestamp

            def process(self, **kwargs):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Queue:
            def iterator(self):
                return self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def __aiter__(self):
                async def messages():
                    for message in (
                        Message(body, now - timedelta(seconds=21)),
                        Message(body, now + timedelta(seconds=6)),
                        Message(b"bad", now),
                        Message(body, now),
                    ):
                        yield message
                return messages()

        ready = asyncio.Event()
        record = AsyncMock()
        with patch("flamethrower.rabbit_presence.sync_to_async", return_value=record):
            with self.assertLogs("flamethrower.rabbit_presence", level="WARNING"):
                await _consume(Queue(), ready)
        self.assertTrue(ready.is_set())
        record.assert_awaited_once()
        self.assertEqual(record.await_args.args[0]["worker_id"], "worker")

    async def test_worker_starts_heartbeat_and_reports_publish_failure(self):
        exchange = MagicMock()
        exchange.publish = AsyncMock(side_effect=RuntimeError("publish failed"))
        queue = MagicMock()
        iterator = queue.iterator.return_value
        iterator.__aenter__ = AsyncMock(return_value=iterator)
        iterator.__aexit__ = AsyncMock(return_value=False)
        async def messages():
            await asyncio.Event().wait()
            yield None
        iterator.__aiter__.side_effect = messages
        channel = MagicMock()
        channel.set_qos = AsyncMock()
        channel.declare_queue = AsyncMock(return_value=queue)
        channel.declare_exchange = AsyncMock(return_value=exchange)
        connection = MagicMock()
        connection.channel = AsyncMock(return_value=channel)
        connection.close = AsyncMock()
        connection.closed.return_value = asyncio.get_running_loop().create_future()
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"FLAMETHROWER_RABBITMQ_URL": "amqp://test"}):
                with patch("aio_pika.connect", new=AsyncMock(return_value=connection)):
                    with self.assertRaisesRegex(RuntimeError, "publish failed"):
                        await run_worker("worker-1", directory, ["agent"])
        message = exchange.publish.await_args.args[0]
        self.assertEqual(decode_heartbeat(message.body)["worker_id"], "worker-1")
        connection.close.assert_awaited_once()

    async def test_listener_failure_clears_health(self):
        stop = threading.Event()
        _healthy.set()
        async def sleep(_):
            stop.set()
        with patch("flamethrower.rabbit_presence.broker_url", side_effect=ValueError("not configured")):
            with patch("flamethrower.rabbit_presence.asyncio.sleep", side_effect=sleep):
                with self.assertLogs("flamethrower.rabbit_presence", level="ERROR"):
                    await _listen(stop)
        self.assertFalse(_healthy.is_set())


class PresenceStorageTests(TransactionTestCase):
    def test_instance_refresh_and_old_message_does_not_overwrite(self):
        now = timezone.now()
        first = {"worker_id": "worker", "instance_id": str(uuid.uuid4()), "version": 1}
        second = {**first, "instance_id": str(uuid.uuid4())}
        _record(first, now)
        _record(second, now + timedelta(seconds=5))
        _record(first, now)
        row = WorkerPresence.objects.get(worker_id="worker")
        self.assertEqual(str(row.instance_id), second["instance_id"])
        self.assertEqual(row.last_seen, now + timedelta(seconds=5))


class PresencePageTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.known = AcpEndpoint.objects.create(name="Known", worker_id="known")
        self.known_presence = WorkerPresence.objects.create(
            worker_id="known", instance_id=uuid.uuid4(), version=1, last_seen=self.now,
        )
        self.unknown = WorkerPresence.objects.create(
            worker_id="unknown", instance_id=uuid.uuid4(), version=1, last_seen=self.now,
        )

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_known_unknown_and_stale_status(self, _available):
        response = self.client.get(reverse("acp_list"))
        self.assertContains(response, "Connected")
        self.assertContains(response, "unknown")
        self.assertContains(response, "Pending")
        self.assertEqual(response.context["rows"][0]["presence_status"], "Connected")
        self.known_presence.last_seen = self.now - timedelta(seconds=21)
        self.known_presence.save()
        response = self.client.get(reverse("acp_list"))
        self.assertEqual(response.context["rows"][0]["presence_status"], "Stale / offline")
        self.assertTrue(AcpEndpoint.objects.filter(pk=self.known.pk).exists())

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=False)
    def test_unavailable_never_shows_old_data_as_connected(self, _available):
        response = self.client.get(reverse("acp_list"))
        self.assertContains(response, "Discovery unavailable")
        self.assertNotContains(response, ">Connected<")
        self.assertEqual(response.context["rows"][0]["presence_status"], "Discovery unavailable")

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=False)
    def test_pending_indicators_and_status_include_stale_presence_when_discovery_is_unavailable(self, _available):
        self.unknown.last_seen = self.now - timedelta(days=1)
        self.unknown.save(update_fields=["last_seen"])

        page = self.client.get(reverse("task_list"))
        self.assertTrue(page.context["has_pending_acp"])
        self.assertContains(page, 'data-pending-indicator="dot" aria-hidden="true">')
        self.assertContains(page, 'data-pending-indicator="badge">New</span>')
        self.assertEqual(
            self.client.get(reverse("acp_pending_status")).json(),
            {"pending": True},
        )

    def test_empty_pending_state_hides_indicators_and_status_only_allows_get(self):
        self.unknown.delete()

        page = self.client.get(reverse("task_list"))
        self.assertFalse(page.context["has_pending_acp"])
        self.assertContains(page, 'data-pending-indicator="dot" aria-hidden="true" hidden>')
        self.assertContains(page, 'data-pending-indicator="badge" hidden>New</span>')
        self.assertEqual(self.client.get(reverse("acp_pending_status")).json(), {"pending": False})
        self.assertEqual(self.client.post(reverse("acp_pending_status")).status_code, 405)

    def test_add_discovered_requires_csrf_approves_and_clears_pending_state(self):
        url = reverse("acp_add_discovered", args=[self.unknown.pk])
        self.assertEqual(Client(enforce_csrf_checks=True).post(url).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertFalse(AcpEndpoint.objects.filter(worker_id="unknown").exists())
        response = self.client.post(url, follow=True)
        self.assertEqual(response.redirect_chain[-1][1], 302)
        self.assertContains(response, "Worker approved and enabled. It can now receive runs.")
        endpoint = AcpEndpoint.objects.get(worker_id="unknown")
        self.assertTrue(endpoint.enabled)
        self.assertEqual(endpoint.session_limit, 1)
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(self.client.get(reverse("acp_pending_status")).json(), {"pending": False})
        self.known.refresh_from_db()
        self.assertTrue(self.known.enabled)
        self.assertEqual(AgentRun.objects.filter(acp_endpoint=endpoint).count(), 0)

    def test_discovered_approval_handles_concurrent_duplicate(self):
        from django.db import IntegrityError

        url = reverse("acp_add_discovered", args=[self.unknown.pk])
        with patch("tasks.views.acps.AcpEndpoint.objects.create", side_effect=IntegrityError):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(AcpEndpoint.objects.filter(worker_id="unknown").exists())

    def test_existing_endpoint_history_survives_stale_presence(self):
        run = AgentRun.objects.create(
            stage="project", task_version=0, acp_endpoint=self.known,
            request_snapshot="Original", plan_snapshot="", status=AgentRun.Status.COMPLETED,
        )
        self.known_presence.last_seen = self.now - timedelta(seconds=21)
        self.known_presence.save()
        self.client.get(reverse("acp_list"))
        run.refresh_from_db()
        self.assertEqual(run.acp_endpoint, self.known)
        self.assertEqual(run.request_snapshot, "Original")


@skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "Set test broker URL for live RabbitMQ checks.")
class LivePresenceTests(TransactionTestCase):
    def test_launcher_starts_listener_and_discovers_worker(self):
        worker_id = f"presence-launcher-{uuid.uuid4().hex}"
        environment = os.environ.copy()
        environment["FLAMETHROWER_RABBITMQ_URL"] = environment["FLAMETHROWER_TEST_RABBITMQ_URL"]
        worker_environment = {
            **environment,
            "FLAMETHROWER_RABBITMQ_URL": environment.get(
                "FLAMETHROWER_TEST_RABBITMQ_WORKER_URL", environment["FLAMETHROWER_TEST_RABBITMQ_URL"],
            ),
        }
        with tempfile.TemporaryDirectory() as project:
            launcher = subprocess.Popen(
                [sys.executable, "-c", "from flamethrower.launcher import main; main()", "--no-browser", project],
                env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            worker = None
            try:
                worker = subprocess.Popen(
                    [sys.executable, "-m", "flamethrower.rabbit_worker", "--worker-id", worker_id,
                     "--project", project], env=worker_environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                root = os.path.join(project, ".flamethrower")
                record_path = os.path.join(root, "server.json")
                database_path = os.path.join(root, "tasks.sqlite3")
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if launcher.poll() is not None or worker.poll() is not None:
                        self.fail("Launcher or worker exited before discovery.")
                    if os.path.exists(record_path) and os.path.exists(database_path):
                        try:
                            with closing(sqlite3.connect(database_path)) as db:
                                row = db.execute(
                                    "SELECT worker_id FROM tasks_workerpresence WHERE worker_id = ?", (worker_id,),
                                ).fetchone()
                            if row:
                                with open(record_path, encoding="utf-8") as file:
                                    port = json.load(file)["port"]
                                with urllib.request.urlopen(f"http://127.0.0.1:{port}/acps/", timeout=5) as response:
                                    page = response.read().decode("utf-8")
                                self.assertIn(worker_id, page)
                                self.assertIn("Connected", page)
                                break
                        except sqlite3.OperationalError:
                            pass
                    time.sleep(0.2)
                else:
                    self.fail("Launcher did not discover the worker.")
            finally:
                if worker is not None and worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=10)
                if launcher.poll() is None:
                    launcher.terminate()
                    launcher.wait(timeout=10)

    def test_discovery_stale_add_enable_and_dispatch(self):
        from asgiref.sync import async_to_sync
        from acp.interfaces import Client as AcpClient
        from flamethrower.rabbit_transport import connect_worker, open_worker
        from tasks.acp import AcpUnavailable, create_project_run
        from tasks.agent_scheduler import claim_next_run
        from tasks.tests.test_rabbit_transport import FAKE_ACP

        worker_id = f"presence-test-{uuid.uuid4().hex}"
        environment = os.environ.copy()
        environment["FLAMETHROWER_RABBITMQ_URL"] = environment["FLAMETHROWER_TEST_RABBITMQ_URL"]
        worker_environment = {
            **environment,
            "FLAMETHROWER_RABBITMQ_URL": environment.get(
                "FLAMETHROWER_TEST_RABBITMQ_WORKER_URL", environment["FLAMETHROWER_TEST_RABBITMQ_URL"],
            ),
        }
        process = None
        with tempfile.TemporaryDirectory() as project, patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": environment["FLAMETHROWER_RABBITMQ_URL"],
        }):
            stop, listener = start_presence_listener()
            def wait_for(predicate, seconds=15):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    result = predicate()
                    if result:
                        return result
                    time.sleep(0.1)
                self.fail("Timed out waiting for RabbitMQ presence.")

            def start_worker():
                return subprocess.Popen(
                    [sys.executable, "-m", "flamethrower.rabbit_worker", "--worker-id", worker_id,
                     "--project", project, "--command", sys.executable, "-u", "-c", FAKE_ACP],
                    env=worker_environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )

            try:
                wait_for(discovery_available)
                process = start_worker()
                row = wait_for(lambda: WorkerPresence.objects.filter(worker_id=worker_id).first())
                original_instance = row.instance_id
                self.assertContains(self.client.get(reverse("acp_list")), "Connected")
                with self.assertRaises(AcpUnavailable):
                    create_project_run("Test")
                process.terminate()
                process.wait(timeout=10)
                process = None
                wait_for(lambda: timezone.now() - WorkerPresence.objects.get(pk=row.pk).last_seen > timedelta(seconds=TIMEOUT), seconds=25)
                self.assertContains(self.client.get(reverse("acp_list")), "Stale / offline")
                self.assertEqual(self.client.post(reverse("acp_add_discovered", args=[row.pk])).status_code, 302)
                endpoint = AcpEndpoint.objects.get(worker_id=worker_id)
                self.assertFalse(endpoint.enabled)
                with self.assertRaises(AcpUnavailable):
                    create_project_run("Test", endpoint)
                process = start_worker()
                wait_for(lambda: WorkerPresence.objects.get(pk=row.pk).instance_id != original_instance)
                self.assertEqual(self.client.post(reverse("acp_edit", args=[endpoint.pk]), {
                    "name": endpoint.name, "worker_id": worker_id, "priority": 1,
                    "session_limit": 1, "enabled": "on",
                }).status_code, 302)
                endpoint.refresh_from_db()
                self.assertTrue(endpoint.enabled)
                run = create_project_run("Test", endpoint)
                self.assertEqual(claim_next_run().pk, run.pk)

                async def probe():
                    class Probe(AcpClient):
                        async def session_update(self, session_id, update, **kwargs):
                            return None
                    reader, writer = await open_worker(worker_id)
                    client = connect_worker(Probe(), reader, writer)
                    try:
                        response = await asyncio.wait_for(client.initialize(protocol_version=1), 10)
                        self.assertEqual(response.protocol_version, 1)
                    finally:
                        await client.close()
                        writer.close()
                        await writer.wait_closed()
                async_to_sync(probe)()
            finally:
                if process is not None:
                    process.terminate()
                    process.wait(timeout=10)
                stop.set()
                listener.join(timeout=20)
                self.assertFalse(listener.is_alive())
