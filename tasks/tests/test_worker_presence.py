import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from contextlib import closing, redirect_stderr
from datetime import timedelta
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from io import StringIO
from unittest import IsolatedAsyncioTestCase, TestCase as UnitTestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch

from flamethrower.presence_protocol import (
    MAX_BODY, MAX_HOSTNAME_BYTES, MAX_OS_BYTES, MAX_PROJECT_FOLDER_BYTES, TIMEOUT,
    decode_heartbeat, encode_heartbeat, publish_heartbeats,
)
from flamethrower.rabbit_presence import _consume, _listen, _record, _healthy, discovery_available, start_presence_listener
from flamethrower.rabbit_worker import run_worker
from tasks.models import AcpEndpoint, AgentRun, WorkerPresence


class PresenceProtocolTests(UnitTestCase):
    def test_v3_round_trip_requires_all_fields(self):
        instance = str(uuid.uuid4())
        metadata = {"os": "Linux", "hostname": "worker-host", "project_folder": "/workspace"}
        data = decode_heartbeat(encode_heartbeat("worker", instance, metadata, session_limit=5))
        self.assertEqual(data, {
            "worker_id": "worker", "instance_id": instance, "version": 3, **metadata, "session_limit": 5,
        })
        self.assertEqual(set(data), {
            "worker_id", "instance_id", "version", "os", "hostname", "project_folder", "session_limit",
        })
        for invalid in (0, -1, True, 2147483648):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                encode_heartbeat("worker", instance, metadata, session_limit=invalid)

    def test_v3_field_and_body_boundaries_include_multibyte_values(self):
        valid = {
            "worker_id": "worker-1",
            "instance_id": str(uuid.uuid4()),
            "version": 3,
            "os": "é" * (MAX_OS_BYTES // 2),
            "hostname": "é" * (MAX_HOSTNAME_BYTES // 2),
            "project_folder": "/" + "p" * (MAX_PROJECT_FOLDER_BYTES - 1),
            "session_limit": 5,
        }
        body = json.dumps(valid, separators=(",", ":")).encode()
        self.assertEqual(decode_heartbeat(body), valid)

        boundary_body = body + b" " * (MAX_BODY - len(body))
        self.assertEqual(decode_heartbeat(boundary_body), valid)
        with self.assertRaises(ValueError):
            decode_heartbeat(boundary_body + b" ")

        for field, value in (
                ("os", "é" * (MAX_OS_BYTES // 2 + 1)),
                ("hostname", "é" * (MAX_HOSTNAME_BYTES // 2 + 1)),
                ("project_folder", "/" + "p" * MAX_PROJECT_FOLDER_BYTES),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                decode_heartbeat(json.dumps({**valid, field: value}).encode())

    def test_rejects_legacy_incomplete_malformed_duplicate_and_mistyped_messages(self):
        valid = {
            "worker_id": "worker-1",
            "instance_id": str(uuid.uuid4()),
            "version": 3,
            "os": "Linux",
            "hostname": "host",
            "project_folder": "/workspace",
            "session_limit": 5,
        }
        v1 = {key: valid[key] for key in ("worker_id", "instance_id", "version")}
        v1["version"] = 1
        v2 = {key: valid[key] for key in ("worker_id", "instance_id", "version", "os", "hostname", "project_folder")}
        v2["version"] = 2
        metadata_free = {key: valid[key] for key in ("worker_id", "instance_id", "version", "session_limit")}
        invalid = [
            json.dumps(v1).encode(), json.dumps(v2).encode(), json.dumps(metadata_free).encode(),
            json.dumps({key: value for key, value in valid.items() if key != "os"}).encode(),
            json.dumps({**valid, "unexpected": "field"}).encode(),
            b"x" * (MAX_BODY + 1), b"{", b"\xff",
            json.dumps(valid, separators=(",", ":")).replace(
                '"hostname":"host"', '"hostname":"host","hostname":"other"',
            ).encode(),
            json.dumps({**valid, "worker_id": "../bad"}).encode(),
            json.dumps({**valid, "worker_id": "x" * 65}).encode(),
            json.dumps({**valid, "version": True}).encode(),
            json.dumps({**valid, "version": 4}).encode(),
            json.dumps({**valid, "instance_id": "invalid"}).encode(),
            json.dumps({**valid, "session_limit": True}).encode(),
            json.dumps({**valid, "os": ""}).encode(),
            json.dumps({**valid, "hostname": None}).encode(),
            json.dumps({**valid, "project_folder": "\ud800"}).encode(),
        ]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(ValueError):
                decode_heartbeat(body)


class HeartbeatTests(IsolatedAsyncioTestCase):
    async def test_publishes_immediately_and_refreshes(self):
        from aio_pika import DeliveryMode

        exchange = AsyncMock()
        instance = str(uuid.uuid4())
        metadata = {"os": "Linux", "hostname": "worker-host", "project_folder": "/workspace"}
        with patch("flamethrower.presence_protocol.asyncio.sleep", new=AsyncMock(side_effect=[None, asyncio.CancelledError])):
            with self.assertRaises(asyncio.CancelledError):
                await publish_heartbeats(exchange, "worker-1", instance, metadata, session_limit=5)
        self.assertEqual(exchange.publish.await_count, 2)
        for call in exchange.publish.await_args_list:
            message = call.args[0]
            self.assertEqual(decode_heartbeat(message.body), {
                "worker_id": "worker-1", "instance_id": instance, "version": 3,
                **metadata, "session_limit": 5,
            })
            self.assertEqual(message.content_type, "application/json")
            self.assertEqual(message.delivery_mode, DeliveryMode.NOT_PERSISTENT)
            self.assertIsNotNone(message.timestamp)
            self.assertEqual(message.expiration, timedelta(seconds=TIMEOUT))
            self.assertEqual(call.kwargs, {
                "routing_key": "worker.heartbeat", "mandatory": False, "timeout": 10,
            })

    async def test_invalid_metadata_fails_without_publishing(self):
        exchange = AsyncMock()
        with self.assertRaises(ValueError):
            await publish_heartbeats(
                exchange, "worker-1", str(uuid.uuid4()),
                {"os": "", "hostname": "host", "project_folder": "/workspace"}, session_limit=5,
            )
        exchange.publish.assert_not_awaited()

    async def test_consumer_rejects_expired_malformed_and_future_messages(self):
        body = encode_heartbeat(
            "worker", str(uuid.uuid4()),
            {"os": "Linux", "hostname": "host", "project_folder": "/workspace"},
            session_limit=5,
        )
        legacy_body = json.dumps({
            "worker_id": "legacy", "instance_id": str(uuid.uuid4()), "version": 1,
        }).encode()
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
                            Message(legacy_body, now),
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
            project = os.path.join(directory, "child")
            os.mkdir(project)
            output = StringIO()
            with redirect_stderr(output):
                with patch.dict(os.environ, {"FLAMETHROWER_RABBITMQ_URL": "amqp://test"}):
                    with patch("flamethrower.rabbit_worker.platform.system", return_value="Linux"):
                        with patch("flamethrower.rabbit_worker.socket.gethostname", return_value="worker-host"):
                            with patch("aio_pika.connect", new=AsyncMock(return_value=connection)):
                                with self.assertRaisesRegex(RuntimeError, "publish failed"):
                                    await run_worker("worker-1", os.path.join(project, "..", "child"), ["agent"])
            self.assertNotIn(os.path.realpath(project), output.getvalue())
        message = exchange.publish.await_args.args[0]
        decoded = decode_heartbeat(message.body)
        self.assertEqual(decoded["worker_id"], "worker-1")
        self.assertEqual(decoded["version"], 3)
        self.assertEqual(decoded["session_limit"], 5)
        self.assertEqual(decoded["os"], "Linux")
        self.assertEqual(decoded["hostname"], "worker-host")
        self.assertEqual(decoded["project_folder"], os.path.realpath(project))
        connection.close.assert_awaited_once()

    async def test_worker_metadata_failures_abort_before_broker_connection(self):
        failures = (
            (OSError("private-hostname"), True),
            ({"os": "", "hostname": "secret-host", "project_folder": "/secret/path"}, False),
        )
        for result, raises in failures:
            with self.subTest(raises=raises), tempfile.TemporaryDirectory() as directory:
                connect = AsyncMock()
                with patch.dict(os.environ, {"FLAMETHROWER_RABBITMQ_URL": "amqp://test"}):
                    with patch(
                            "flamethrower.rabbit_worker.collect_presence_metadata",
                            side_effect=result if raises else None,
                            **({} if raises else {"return_value": result}),
                    ):
                        with patch("aio_pika.connect", new=connect):
                            with self.assertLogs("flamethrower.rabbit_worker", level="ERROR") as captured:
                                with self.assertRaisesRegex(ValueError, "startup aborted"):
                                    await run_worker("worker-1", directory, ["agent"])
                self.assertIn("metadata validation failed", captured.output[0])
                self.assertNotIn("secret", captured.output[0])
                self.assertNotIn("private-hostname", captured.output[0])
                connect.assert_not_awaited()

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
    def test_persists_latest_v3_record_and_rejects_ties_and_older_reports(self):
        now = timezone.now()
        first = {
            "worker_id": "worker",
            "instance_id": str(uuid.uuid4()),
            "version": 3,
            "session_limit": 4,
            "os": "Linux",
            "hostname": "first-host",
            "project_folder": "/first/project",
        }
        second = {
            **first,
            "instance_id": str(uuid.uuid4()),
            "session_limit": 7,
            "os": "macOS",
            "hostname": "second-host",
            "project_folder": "/second/project",
        }
        _record(first, now)
        accepted_at = now + timedelta(seconds=5)
        _record(second, accepted_at)
        _record(first, accepted_at)
        _record(first, now)
        row = WorkerPresence.objects.get(worker_id="worker")
        self.assertEqual(str(row.instance_id), second["instance_id"])
        self.assertEqual(row.version, second["version"])
        self.assertEqual(row.session_limit, second["session_limit"])
        self.assertEqual(row.os, second["os"])
        self.assertEqual(row.hostname, second["hostname"])
        self.assertEqual(row.project_folder, second["project_folder"])
        self.assertEqual(row.last_seen, accepted_at)

    def test_concurrent_reports_keep_metadata_from_newest_timestamp(self):
        from concurrent.futures import ThreadPoolExecutor

        now = timezone.now()
        baseline = {
            "worker_id": "worker",
            "instance_id": str(uuid.uuid4()),
            "version": 3,
            "session_limit": 4,
            "os": "Linux",
            "hostname": "baseline-host",
            "project_folder": "/baseline/project",
        }
        earlier = {
            **baseline,
            "instance_id": str(uuid.uuid4()),
            "hostname": "earlier-host",
        }
        latest = {
            **baseline,
            "instance_id": str(uuid.uuid4()),
            "hostname": "latest-host",
        }
        _record(baseline, now)
        barrier = threading.Barrier(2)

        def record(data, timestamp):
            barrier.wait(timeout=5)
            _record(data, timestamp)

        with ThreadPoolExecutor(max_workers=2) as executor:
            earlier_report = executor.submit(record, earlier, now + timedelta(seconds=1))
            latest_report = executor.submit(record, latest, now + timedelta(seconds=2))
            earlier_report.result(timeout=10)
            latest_report.result(timeout=10)

        row = WorkerPresence.objects.get(worker_id="worker")
        self.assertEqual(str(row.instance_id), latest["instance_id"])
        self.assertEqual(row.hostname, latest["hostname"])
        self.assertEqual(row.last_seen, now + timedelta(seconds=2))

    def test_existing_rows_can_retain_null_metadata(self):
        row = WorkerPresence.objects.create(
            worker_id="pre-metadata",
            instance_id=uuid.uuid4(),
            version=3,
            session_limit=5,
            last_seen=timezone.now(),
        )
        self.assertIsNone(row.os)
        self.assertIsNone(row.hostname)
        self.assertIsNone(row.project_folder)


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

    def test_worker_metadata_is_last_reported_on_list_and_detail_even_when_stale_or_unavailable(self):
        self.known_presence.os = "<b>Linux</b>"
        self.known_presence.hostname = "known&host"
        self.known_presence.project_folder = "/known/<script>path</script>"
        self.known_presence.last_seen = self.now - timedelta(seconds=21)
        self.known_presence.save()
        self.unknown.os = "<i>macOS</i>"
        self.unknown.hostname = "unknown&host"
        self.unknown.project_folder = "/unknown/<script>path</script>"
        self.unknown.last_seen = self.now - timedelta(seconds=21)
        self.unknown.save()

        with patch("flamethrower.rabbit_presence.discovery_available", return_value=True):
            response = self.client.get(reverse("acp_list"))
            detail = self.client.get(reverse("acp_detail", args=[self.known.pk]))
        self.assertEqual(response.context["rows"][0]["presence_status"], "Stale / offline")
        self.assertEqual(response.context["unknown_workers"][0]["status"], "Stale / offline")
        for value in ("&lt;b&gt;Linux&lt;/b&gt;", "known&amp;host", "/known/&lt;script&gt;path&lt;/script&gt;"):
            self.assertContains(detail, value)
        for value in ("&lt;i&gt;macOS&lt;/i&gt;", "unknown&amp;host", "/unknown/&lt;script&gt;path&lt;/script&gt;"):
            self.assertContains(response, value)
        self.assertNotContains(response, "<script>path</script>")
        self.assertContains(response, "Last-reported OS")
        self.assertContains(response, "Last-reported hostname")
        self.assertContains(response, "Last-reported project folder")

        with patch("flamethrower.rabbit_presence.discovery_available", return_value=False):
            unavailable_response = self.client.get(reverse("acp_list"))
            unavailable_detail = self.client.get(reverse("acp_detail", args=[self.known.pk]))
        self.assertEqual(unavailable_response.context["rows"][0]["presence_status"], "Discovery unavailable")
        self.assertEqual(unavailable_response.context["unknown_workers"][0]["status"], "Discovery unavailable")
        for value in ("&lt;b&gt;Linux&lt;/b&gt;", "known&amp;host", "/known/&lt;script&gt;path&lt;/script&gt;"):
            self.assertContains(unavailable_detail, value)
        for value in ("&lt;i&gt;macOS&lt;/i&gt;", "unknown&amp;host", "/unknown/&lt;script&gt;path&lt;/script&gt;"):
            self.assertContains(unavailable_response, value)

    def test_null_worker_metadata_shows_explicit_placeholders_on_list_and_detail(self):
        response = self.client.get(reverse("acp_list"))
        self.assertEqual(response.content.decode().count('class="worker-metadata">Not reported</td>'), 3)
        detail = self.client.get(reverse("acp_detail", args=[self.known.pk]))
        self.assertContains(detail, "Not reported", count=3)

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_known_unknown_and_stale_status(self, _available):
        response = self.client.get(reverse("acp_list"))
        self.assertContains(response, "Connected")
        self.assertContains(response, "unknown")
        self.assertContains(response, "Pending")
        self.assertContains(response, "Approve and enable")
        self.assertContains(response, "Approval enables the worker to receive runs.")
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
        self.assertContains(page, '<span class="header-settings-pending-badge" data-pending-indicator="badge" hidden>New</span>', html=True)
        self.assertEqual(self.client.get(reverse("acp_pending_status")).json(), {"pending": False})
        self.assertEqual(self.client.post(reverse("acp_pending_status")).status_code, 405)

    def test_add_discovered_requires_csrf_approves_and_clears_pending_state(self):
        url = reverse("acp_add_discovered", args=[self.unknown.pk])
        self.assertEqual(Client(enforce_csrf_checks=True).post(url).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertFalse(AcpEndpoint.objects.filter(worker_id="unknown").exists())
        response = self.client.post(url, follow=True)
        self.assertEqual(response.redirect_chain[-1][1], 302)
        self.assertContains(response, "Worker approved and enabled.")
        endpoint = AcpEndpoint.objects.get(worker_id="unknown")
        self.assertTrue(endpoint.enabled)
        self.assertEqual(endpoint.session_limit, 5)
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(AcpEndpoint.objects.filter(worker_id="unknown").count(), 1)
        self.assertEqual(self.client.get(reverse("acp_pending_status")).json(), {"pending": False})
        self.known.refresh_from_db()
        self.assertTrue(self.known.enabled)
        self.assertEqual(AgentRun.objects.filter(acp_endpoint=endpoint).count(), 0)

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_approval_checks_the_new_worker_and_caches_its_models(self, _available):
        from acp.schema import NewSessionResponse

        self.unknown.version = 3
        self.unknown.session_limit = 5
        self.unknown.save(update_fields=["version", "session_limit"])
        session = NewSessionResponse.model_validate({
            "sessionId": "session", "configOptions": [{
                "id": "model", "type": "select", "name": "Model", "category": "model",
                "currentValue": "example", "options": [{"value": "example", "name": "Example model"}],
            }],
        })
        with patch("tasks.acp._check_endpoint_connection", new_callable=AsyncMock, return_value=session) as probe:
            response = self.client.post(reverse("acp_add_discovered", args=[self.unknown.pk]), follow=True)
        endpoint = AcpEndpoint.objects.get(worker_id=self.unknown.worker_id)
        self.assertEqual(probe.await_count, 1)
        self.assertEqual(probe.await_args.args[0].pk, endpoint.pk)
        self.assertEqual(endpoint.available_models, [{"id": "example", "name": "Example model"}])
        self.assertIsNotNone(endpoint.models_checked_at)
        self.assertIsNotNone(endpoint.last_success_at)
        self.assertContains(response, "Discovered 1 model choices")
        self.known.refresh_from_db()
        self.assertIsNone(self.known.last_checked_at)

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_approval_keeps_worker_enabled_and_reports_failed_check(self, _available):
        self.unknown.version = 3
        self.unknown.session_limit = 5
        self.unknown.save(update_fields=["version", "session_limit"])
        with (
            patch("tasks.acp._check_endpoint_connection", new_callable=AsyncMock, side_effect=RuntimeError("Probe failed")),
            self.assertLogs("tasks.views.acps", level="ERROR"),
        ):
            response = self.client.post(reverse("acp_add_discovered", args=[self.unknown.pk]), follow=True)
        endpoint = AcpEndpoint.objects.get(worker_id=self.unknown.worker_id)
        self.assertTrue(endpoint.enabled)
        self.assertEqual(endpoint.last_error, "Probe failed")
        self.assertContains(response, "Worker approved, but its connection check failed: Probe failed")

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_approval_reports_and_records_timeout(self, _available):
        self.unknown.version = 3
        self.unknown.session_limit = 5
        self.unknown.save(update_fields=["version", "session_limit"])
        with (
            patch("tasks.acp._check_endpoint_connection", new_callable=AsyncMock, side_effect=TimeoutError()),
            self.assertLogs("tasks.views.acps", level="ERROR"),
        ):
            response = self.client.post(reverse("acp_add_discovered", args=[self.unknown.pk]), follow=True)
        endpoint = AcpEndpoint.objects.get(worker_id=self.unknown.worker_id)
        self.assertTrue(endpoint.enabled)
        self.assertEqual(endpoint.last_error, "TimeoutError")
        self.assertContains(response, "connection check failed: TimeoutError")

    @patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
    def test_approval_reports_busy_or_offline_worker_without_blocking_approval(self, _available):
        from flamethrower.rabbit_transport import WorkerCapacityUnavailable

        self.unknown.version = 3
        self.unknown.session_limit = 5
        self.unknown.save(update_fields=["version", "session_limit"])
        with patch("tasks.views.acps.check_endpoint_connection", side_effect=WorkerCapacityUnavailable):
            response = self.client.post(reverse("acp_add_discovered", args=[self.unknown.pk]), follow=True)
        self.assertContains(response, "The new worker is busy")
        self.assertTrue(AcpEndpoint.objects.get(worker_id=self.unknown.worker_id).enabled)

        offline = WorkerPresence.objects.create(
            worker_id="offline", instance_id=uuid.uuid4(), version=3, session_limit=5,
            last_seen=self.now - timedelta(days=1),
        )
        with patch("tasks.views.acps.check_endpoint_connection") as probe:
            response = self.client.post(reverse("acp_add_discovered", args=[offline.pk]), follow=True)
        probe.assert_not_called()
        self.assertContains(response, "Worker offline or presence stale")
        self.assertTrue(AcpEndpoint.objects.get(worker_id=offline.worker_id).enabled)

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
    def test_approval_queries_a_live_worker(self):
        from tasks.tests.test_rabbit_transport import FAKE_ACP

        worker_id = f"presence-approval-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as project, patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"],
        }):
            stop, listener = start_presence_listener()
            process = subprocess.Popen(
                [sys.executable, "-m", "flamethrower.rabbit_worker", "--worker-id", worker_id,
                 "--project", project, "--command", sys.executable, "-u", "-c", FAKE_ACP],
                env=os.environ.copy(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    presence = WorkerPresence.objects.filter(worker_id=worker_id).first()
                    if presence and discovery_available():
                        break
                    if process.poll() is not None:
                        self.fail("Worker exited before discovery.")
                    time.sleep(.1)
                else:
                    self.fail("Worker discovery timed out.")
                response = self.client.post(reverse("acp_add_discovered", args=[presence.pk]))
                self.assertEqual(response.status_code, 302)
                endpoint = AcpEndpoint.objects.get(worker_id=worker_id)
                self.assertIsNotNone(endpoint.last_success_at)
                self.assertIsNotNone(endpoint.models_checked_at)
                self.assertEqual(endpoint.available_models, [])
                self.assertFalse(endpoint.runs.exists())
            finally:
                process.terminate()
                process.wait(timeout=10)
                stop.set()
                listener.join(timeout=20)
                self.assertFalse(listener.is_alive())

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
                self.assertFalse(AcpEndpoint.objects.filter(worker_id=worker_id).exists())
                process.terminate()
                process.wait(timeout=10)
                process = None
                wait_for(lambda: timezone.now() - WorkerPresence.objects.get(pk=row.pk).last_seen > timedelta(seconds=TIMEOUT), seconds=25)
                self.assertContains(self.client.get(reverse("acp_list")), "Stale / offline")
                self.assertEqual(self.client.post(reverse("acp_add_discovered", args=[row.pk])).status_code, 302)
                endpoint = AcpEndpoint.objects.get(worker_id=worker_id)
                self.assertTrue(endpoint.enabled)
                process = start_worker()
                wait_for(lambda: WorkerPresence.objects.get(pk=row.pk).instance_id != original_instance)
                run = create_project_run("Test", endpoint)
                claimed = claim_next_run()
                self.assertEqual(claimed.pk, run.pk)

                async def probe():
                    class Probe(AcpClient):
                        async def session_update(self, session_id, update, **kwargs):
                            return None

                    reader, writer = await open_worker(worker_id, instance_id=claimed.worker_instance_id)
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
