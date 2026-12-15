import asyncio
import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from flamethrower.rabbit_worker import (
    LocalApiGateway,
    MAX_MESSAGE_SIZE,
    Channel,
    ProtocolError,
    RabbitWorker,
    agent_command_arguments,
    parse_args,
    worker_permission_judge_enabled,
    flamethrower_mcp_server,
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

    def test_session_requests_attach_flamethrower_mcp_server_for_the_worker_project(self):
        project = Path("/work/project")
        server = flamethrower_mcp_server(project, "/tmp/gateway.json")
        other = {"name": "other", "command": "/bin/other", "args": [], "env": []}
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "x", "mcpServers": [
                other, {"name": "flamethrower", "command": "/elsewhere", "args": ["/wrong"], "env": []},
            ]}},
            {"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"cwd": "x"}},
            {"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {"prompt": []}},
        ]
        rewritten = rewrite_acp_frames(
            b"".join(json.dumps(frame).encode("utf-8") + b"\n" for frame in frames), project, server,
        )
        values = [json.loads(frame) for frame in rewritten.splitlines()]
        self.assertEqual(values[0]["params"]["mcpServers"], [other, server])
        self.assertEqual(values[1]["params"]["mcpServers"], [server])
        self.assertNotIn("mcpServers", values[2]["params"])
        self.assertEqual(server["args"], ["-m", "flamethrower.mcp_stdio", str(project)])
        self.assertIn({"name": "FLAMETHROWER_API_CONNECTION", "value": "/tmp/gateway.json"}, server["env"])

    def test_copilot_launch_overrides_global_flamethrower_mcp_config(self):
        server = flamethrower_mcp_server(Path("/work/project"), "/tmp/gateway.json")
        self.assertEqual(agent_command_arguments("/usr/bin/gemini", ["--acp"], server), ["--acp"])
        for executable in ("/usr/bin/junie", "/programs/junie.exe"):
            self.assertEqual(agent_command_arguments(executable, ["--acp", "true"], server), ["--acp", "true"])
        arguments = agent_command_arguments("/opt/homebrew/bin/copilot", ["--acp"], server)
        self.assertEqual(arguments[:2], ["--acp", "--additional-mcp-config"])
        config = json.loads(arguments[2])["mcpServers"]["flamethrower"]
        self.assertEqual(config["args"], server["args"])
        self.assertEqual(config["env"]["FLAMETHROWER_API_CONNECTION"], "/tmp/gateway.json")

    def test_junie_preset_and_custom_commands_preserve_copilot_as_default(self):
        common = ["--worker-id", "test-worker", "--project", "."]
        self.assertEqual(parse_args(common).command, ["copilot", "--acp"])
        selected = parse_args([*common, "--agent", "junie", "--session-limit", "2"])
        self.assertEqual(selected.command, ["junie", "--acp", "true"])
        self.assertEqual(selected.session_limit, 2)
        custom = ["/programs/junie.exe", "--acp", "true", "--skip-update-check"]
        self.assertEqual(parse_args([*common, "--command", *custom]).command, custom)
        for arguments in (
                ["--agent", "unknown"], ["--command"],
                ["--agent", "junie", "--command", "other"],
        ):
            with self.subTest(arguments=arguments), patch("sys.stderr"), self.assertRaises(SystemExit):
                parse_args([*common, *arguments])

    def test_junie_workers_do_not_require_the_copilot_permission_judge(self):
        with patch("flamethrower.permission_judge.enabled", return_value=True) as enabled:
            for command in (["junie", "--acp", "true"], ["/programs/junie.exe", "--acp", "true"]):
                self.assertFalse(worker_permission_judge_enabled(command))
            enabled.assert_not_called()
            self.assertTrue(worker_permission_judge_enabled(["copilot", "--acp"]))
            enabled.assert_called_once_with()
        with patch.dict(os.environ, {"FLAMETHROWER_PERMISSION_JUDGE": "0"}):
            self.assertFalse(worker_permission_judge_enabled(["copilot", "--acp"]))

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
    async def test_close_removes_only_the_session_image_directory(self):
        with TemporaryDirectory() as directory:
            worker = RabbitWorker("worker", directory, ["agent"], session_limit=1)
            path = Path(directory) / "connection.json"
            path.write_text("{}")
            images = Path(directory) / ".flamethrower-images-test"
            images.mkdir()
            (images / "attachment.png").write_bytes(b"image")
            unrelated = Path(directory) / "keep.png"
            unrelated.write_bytes(b"keep")
            channel_id = str(uuid.uuid4())
            worker.channels[channel_id] = Channel(
                channel_id, "amq.gen-reply", None, SimpleNamespace(returncode=0),
                SimpleNamespace(close=AsyncMock()), str(path), image_directory=str(images),
            )
            with patch("flamethrower.rabbit_worker.stop_process", new=AsyncMock()):
                await worker._close(channel_id, notify=False)
            self.assertFalse(images.exists())
            self.assertEqual(unrelated.read_bytes(), b"keep")

    async def test_failed_process_termination_retains_capacity(self):
        with TemporaryDirectory() as directory:
            worker = RabbitWorker("worker", directory, ["agent"], session_limit=1)
            path = Path(directory) / "connection.json"
            path.write_text("{}")
            channel_id = str(uuid.uuid4())
            process = SimpleNamespace(returncode=None)
            gateway = SimpleNamespace(close=AsyncMock())
            worker.channels[channel_id] = Channel(
                channel_id, "amq.gen-reply", None, process, gateway, str(path),
            )
            with patch("flamethrower.rabbit_worker.stop_process", new=AsyncMock(side_effect=TimeoutError)):
                with self.assertRaises(TimeoutError):
                    await worker._close(channel_id, notify=True)
            self.assertIn(channel_id, worker.channels)
            self.assertFalse(path.exists())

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

    async def test_api_gateway_rejects_oversized_body_and_closes(self):
        writer = SimpleNamespace(output=bytearray(), closed=False)
        writer.write = writer.output.extend
        writer.drain = AsyncMock()
        writer.close = lambda: setattr(writer, "closed", True)
        writer.wait_closed = AsyncMock()
        reader = asyncio.StreamReader()
        reader.feed_data(f"POST /api/tasks/ HTTP/1.1\r\nContent-Length: {MAX_MESSAGE_SIZE + 1}\r\n\r\n".encode())
        gateway = LocalApiGateway(None, str(uuid.uuid4()), Path.cwd())
        await gateway._handle_connection(reader, writer)
        self.assertTrue(writer.output.startswith(b"HTTP/1.1 413 Payload Too Large\r\n"))
        self.assertTrue(writer.closed)
