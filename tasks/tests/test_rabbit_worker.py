import asyncio
import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase

from flamethrower.rabbit_worker import (
    LocalApiGateway,
    ProtocolError,
    check_broker_metadata,
    claim_channel,
    rewrite_acp_frames,
    validate_data_sequence,
    validate_open_message,
    valid_server_queue,
)


class RabbitWorkerProtocolTests(TestCase):
    def test_rewrites_only_supported_session_cwd_parameters(self):
        project = Path(r"C:\work\project")
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "elsewhere"}},
            {"jsonrpc": "2.0", "id": 2, "method": "session/resume", "params": {"cwd": "elsewhere"}},
            {"jsonrpc": "2.0", "id": 3, "method": "session/load", "params": {"cwd": "elsewhere"}},
            {"jsonrpc": "2.0", "id": 4, "method": "other", "params": {"cwd": "elsewhere"}},
            {"jsonrpc": "2.0", "id": 5, "method": "session/new", "params": {"path": "elsewhere"}},
        ]
        rewritten = rewrite_acp_frames(
            b"".join(json.dumps(frame).encode("utf-8") + b"\n" for frame in frames),
            project,
        )
        values = [json.loads(frame) for frame in rewritten.splitlines()]
        for value in values[:3]:
            self.assertEqual(value["params"]["cwd"], str(project))
        self.assertEqual(values[3]["params"]["cwd"], "elsewhere")
        self.assertEqual(values[4]["params"], {"path": "elsewhere", "cwd": str(project)})

    def test_open_requires_uuid_and_server_generated_host_queue(self):
        channel_id = str(uuid.uuid4())
        self.assertEqual(
            validate_open_message({
                "channel_id": channel_id,
                "reply_to": "amq.gen-random_queue-123",
                "task_id": 41,
            }),
            (channel_id, "amq.gen-random_queue-123", 41),
        )
        self.assertTrue(valid_server_queue("amq.gen-queue_123"))
        self.assertFalse(valid_server_queue("host-controlled"))
        with self.assertRaises(ProtocolError):
            validate_open_message({
                "channel_id": channel_id,
                "reply_to": "host-controlled",
                "task_id": None,
            })

    def test_channel_ids_cannot_be_claimed_twice_or_exceed_limit(self):
        seen = set()
        channel_id = str(uuid.uuid4())
        claim_channel(channel_id, seen, 0, 1)
        with self.assertRaises(ProtocolError):
            claim_channel(channel_id, seen, 0, 1)
        with self.assertRaises(ProtocolError):
            claim_channel(str(uuid.uuid4()), seen, 1, 1)

    def test_data_sequences_are_contiguous_and_reject_replays(self):
        expected = validate_data_sequence({"seq": 0}, 0)
        self.assertEqual(expected, 1)
        with self.assertRaises(ProtocolError):
            validate_data_sequence({"seq": 0}, expected)
        with self.assertRaises(ProtocolError):
            validate_data_sequence({"seq": True}, expected)

    def test_gateway_health_returns_pid_and_project_proofs_without_token(self):
        project = Path(r"C:\work\project")
        gateway = LocalApiGateway(None, str(uuid.uuid4()), project)
        status, response = gateway._health({"challenge": "challenge-value"})
        self.assertEqual(status, 200)
        token = gateway.token.encode("ascii")
        pid = os.getpid()
        challenge = "challenge-value"
        self.assertEqual(response["pid"], pid)
        self.assertEqual(
            response["proof"],
            hmac.new(token, f"{pid}:{challenge}".encode("ascii"), hashlib.sha256).hexdigest(),
        )
        project_value = os.path.normcase(str(project))
        self.assertEqual(
            response["project_proof"],
            hmac.new(
                token, f"{pid}:{challenge}:{project_value}".encode("utf-8"), hashlib.sha256,
            ).hexdigest(),
        )
        self.assertNotIn(gateway.token, json.dumps(response))


class RabbitWorkerExpirationTests(TestCase):
    def test_decoded_float_expiration_is_seconds_and_raw_string_is_milliseconds(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fresh = SimpleNamespace(timestamp=now - timedelta(seconds=10), expiration=30.0)
        self.assertEqual(check_broker_metadata(fresh, now=now), 10)
        raw = SimpleNamespace(timestamp=now - timedelta(seconds=10), expiration="30000")
        self.assertEqual(check_broker_metadata(raw, now=now), 10)
        stale = SimpleNamespace(timestamp=now - timedelta(seconds=31), expiration=30.0)
        with self.assertRaises(ProtocolError):
            check_broker_metadata(stale, now=now)


class RabbitWorkerGatewayTests(IsolatedAsyncioTestCase):
    async def test_api_gateway_rejects_missing_bearer_token(self):
        class Writer:
            def __init__(self):
                self.output = bytearray()

            def write(self, data):
                self.output.extend(data)

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        reader = asyncio.StreamReader()
        reader.feed_data(b"GET /api/tasks/ HTTP/1.1\r\nHost: localhost\r\n\r\n")
        reader.feed_eof()
        writer = Writer()
        gateway = LocalApiGateway(None, str(uuid.uuid4()), Path.cwd())
        await gateway._handle_connection(reader, writer)
        self.assertTrue(writer.output.startswith(b"HTTP/1.1 401 Unauthorized\r\n"))

