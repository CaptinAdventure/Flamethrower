"""RabbitMQ transport for a local ACP agent worker."""

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .presence_protocol import EXCHANGE, WORKER_ID_RE, encode_heartbeat, publish_heartbeats
else:
    from presence_protocol import EXCHANGE, WORKER_ID_RE, encode_heartbeat, publish_heartbeats

MAX_MESSAGE_SIZE = 8 * 1024 * 1024
MAX_HTTP_HEADERS = 16 * 1024
CHANNEL_IDLE_SECONDS = 30
API_TIMEOUT_SECONDS = 15
ACP_CWD_METHODS = {"session/new", "session/resume", "session/load"}
SERVER_QUEUE_RE = re.compile(r"amq\.gen-[A-Za-z0-9_-]+\Z")
logger = logging.getLogger(__name__)
AGENT_COMMANDS = {
    "copilot": ("copilot", "--acp"),
    "junie": ("junie", "--acp", "true"),
}


class ProtocolError(ValueError):
    pass


def normalize_project(project):
    """Return the absolute project directory used for child cwd and ACP cwd."""
    path = Path(project).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Project is not a directory: {path}")
    return path


def collect_presence_metadata(worker):
    return {
        "os": platform.system(),
        "hostname": socket.gethostname(),
        "project_folder": str(worker.project),
    }


def valid_server_queue(value):
    return isinstance(value, str) and SERVER_QUEUE_RE.fullmatch(value) is not None


def validate_channel_id(value):
    if not isinstance(value, str):
        raise ProtocolError("channel_id must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ProtocolError("channel_id must be a UUID") from error
    if str(parsed) != value.lower():
        raise ProtocolError("channel_id must be a canonical UUID")
    return value


def claim_channel(channel_id, seen_channel_ids, active_count, session_limit):
    """Record each channel ID once and enforce the active channel limit."""
    validate_channel_id(channel_id)
    if channel_id in seen_channel_ids:
        raise ProtocolError("duplicate channel_id")
    seen_channel_ids.add(channel_id)
    if active_count >= session_limit:
        raise ProtocolError("worker session limit reached")


def validate_data_sequence(value, expected):
    sequence = value.get("seq")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence != expected:
        raise ProtocolError(f"unexpected data sequence; expected {expected}")
    return expected + 1


MCP_SERVER_NAME = "flamethrower"


def flamethrower_mcp_server(project, connection_file, image_directory=None):
    """ACP stdio MCP server that reaches Flamethrower through this session's API gateway."""
    result = {
        "name": MCP_SERVER_NAME,
        "command": sys.executable,
        "args": ["-m", "flamethrower.mcp_stdio", str(project)],
        "env": [
            {"name": "FLAMETHROWER_API_CONNECTION", "value": connection_file},
            {"name": "PYTHONPATH", "value": str(Path(__file__).resolve().parent.parent)},
        ],
    }
    if image_directory:
        result["env"].append({"name": "FLAMETHROWER_IMAGE_DIRECTORY", "value": image_directory})
    return result


def agent_command_arguments(executable, arguments, mcp_server):
    """Copilot's global MCP config wins over same-named session servers; override it at launch."""
    if Path(executable).stem.lower() != "copilot":
        return list(arguments)
    config = {"mcpServers": {MCP_SERVER_NAME: {
        "type": "local", "command": mcp_server["command"], "args": mcp_server["args"],
        "env": {item["name"]: item["value"] for item in mcp_server["env"]}, "tools": ["*"],
    }}}
    return [*arguments, "--additional-mcp-config", json.dumps(config)]


def worker_permission_judge_enabled(command):
    if Path(command[0]).stem.lower() == "junie":
        logger.info("Junie worker: not starting the Copilot-only permission judge. Normal permission handling still applies.")
        return False
    from .permission_judge import enabled
    return enabled()


def rewrite_acp_frames(data, project, mcp_server=None):
    """Rewrite cwd, and attach the Flamethrower MCP server, only in the three ACP session initialization requests."""
    if not isinstance(data, bytes):
        raise TypeError("ACP data must be bytes")
    pieces = data.split(b"\n")
    if pieces[-1]:
        raise ProtocolError("ACP data must end with a newline")
    output = []
    for frame in pieces[:-1]:
        if not frame:
            output.append(b"\n")
            continue
        try:
            value = json.loads(frame)
        except (ValueError, UnicodeError) as error:
            raise ProtocolError("invalid newline-delimited ACP JSON") from error
        if (
                isinstance(value, dict)
                and value.get("method") in ACP_CWD_METHODS
                and isinstance(value.get("params"), dict)
        ):
            value["params"]["cwd"] = str(project)
            if mcp_server is not None:
                servers = value["params"].get("mcpServers")
                value["params"]["mcpServers"] = [
                                                    server for server in (servers if isinstance(servers, list) else [])
                                                    if not (isinstance(server, dict) and server.get("name") == MCP_SERVER_NAME)
                                                ] + [mcp_server]
            frame = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        output.append(frame + b"\n")
    return b"".join(output)


def check_broker_metadata(message, *, now=None):
    """Require broker timestamp/expiration and verify the message remains live."""
    timestamp = getattr(message, "timestamp", None)
    expiration = getattr(message, "expiration", None)
    if not isinstance(timestamp, datetime) or expiration is None:
        raise ProtocolError("message is missing broker timestamp or expiration")
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    age = (now - timestamp).total_seconds()
    try:
        # aio-pika decodes AMQP expiration to float seconds; raw AMQP strings are milliseconds.
        if isinstance(expiration, timedelta):
            ttl = expiration.total_seconds()
        elif isinstance(expiration, (bytes, str)):
            ttl = float(expiration) / 1000
        elif isinstance(expiration, (int, float)) and not isinstance(expiration, bool):
            ttl = float(expiration)
        else:
            raise TypeError(type(expiration).__name__)
    except (TypeError, ValueError) as error:
        raise ProtocolError("invalid message expiration") from error
    if ttl <= 0 or age > ttl or age < -30:
        raise ProtocolError("message is expired or has an invalid timestamp")
    return age


def validate_open_message(message):
    data = message
    channel_id = validate_channel_id(data.get("channel_id"))
    reply_to = data.get("reply_to")
    if not valid_server_queue(reply_to):
        raise ProtocolError("reply_to must be a server-generated host queue")
    task_id = data.get("task_id")
    if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1):
        raise ProtocolError("task_id must be a positive integer or null")
    return channel_id, reply_to, task_id


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass
class Channel:
    channel_id: str
    reply_to: str
    task_id: int | None
    process: object
    gateway: object
    connection_file: str
    mcp_server: dict | None = None
    image_directory: str | None = None
    last_activity: float = field(default_factory=time.monotonic)
    input_buffer: bytearray = field(default_factory=bytearray)
    incoming_seq: int = 0
    outgoing_seq: int = 0
    reader_task: asyncio.Task | None = None
    stderr_task: asyncio.Task | None = None
    watchdog_task: asyncio.Task | None = None
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    closing: bool = False
    stderr_tail: bytearray = field(default_factory=bytearray)
    queue: object | None = None
    consumer_tag: str | None = None
    delivery_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def stop_process(process):
    if process.returncode is not None:
        return
    if os.name == "nt":
        cleanup = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(cleanup.wait(), 10)
        if cleanup.returncode and process.returncode is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await asyncio.wait_for(process.wait(), 10)


class LocalApiGateway:
    """Loopback-only API endpoint exposed to one child process."""

    def __init__(self, worker, channel_id, project):
        self.worker = worker
        self.channel_id = channel_id
        self.project = project
        self.token = secrets.token_urlsafe(32)
        self.server = None
        self.pending = {}

    async def start(self):
        self.server = await asyncio.start_server(
            self._handle_connection, "127.0.0.1", 0, limit=MAX_HTTP_HEADERS,
        )
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        for future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError("worker channel closed"))
        self.pending.clear()

    async def resolve(self, request_id, status, body):
        future = self.pending.get(request_id)
        if future is not None and not future.done():
            future.set_result((status, body))

    async def _handle_connection(self, reader, writer):
        status = 400
        body = {"error": "Invalid request."}
        try:
            async with asyncio.timeout(API_TIMEOUT_SECONDS):
                request_line = await reader.readline()
                if len(request_line) > 8192 or not request_line.endswith(b"\r\n"):
                    raise ProtocolError("invalid HTTP request line")
                try:
                    method, target, version = request_line.decode("ascii").strip().split(" ")
                except (UnicodeError, ValueError) as error:
                    raise ProtocolError("invalid HTTP request line") from error
                if version not in ("HTTP/1.0", "HTTP/1.1"):
                    raise ProtocolError("unsupported HTTP version")
                headers = {}
                header_bytes = len(request_line)
                while True:
                    line = await reader.readline()
                    header_bytes += len(line)
                    if not line.endswith(b"\r\n") or header_bytes > MAX_HTTP_HEADERS:
                        raise ProtocolError("invalid or oversized HTTP headers")
                    if line == b"\r\n":
                        break
                    if len(headers) >= 50 or b":" not in line:
                        raise ProtocolError("invalid HTTP header")
                    name, value = line[:-2].split(b":", 1)
                    key = name.decode("ascii").strip().lower()
                    if key in headers:
                        raise ProtocolError("duplicate HTTP header")
                    headers[key] = value.decode("latin-1").strip()
                if "transfer-encoding" in headers:
                    raise ProtocolError("transfer encoding is not supported")
                if method in ("POST", "PATCH") and "content-length" not in headers:
                    raise ProtocolError("POST and PATCH require a content length")
                length_text = headers.get("content-length", "0")
                if not length_text.isdigit():
                    raise ProtocolError("invalid content length")
                length = int(length_text)
                if length > MAX_MESSAGE_SIZE:
                    status, body = 413, {"error": "Request body is too large."}
                    raise _HttpResponseReady
                raw_body = await reader.readexactly(length) if length else b""
                try:
                    payload = json.loads(raw_body) if raw_body else None
                except (ValueError, UnicodeError) as error:
                    raise ProtocolError("request body must be valid JSON") from error

                parts = urlsplit(target)
                if parts.scheme or parts.netloc or parts.fragment or not parts.path.startswith("/api/"):
                    status, body = 404, {"error": "Not found."}
                elif parts.path == "/api/health/":
                    if method != "POST" or not isinstance(payload, dict):
                        status, body = 405, {"error": "Health requires POST JSON."}
                    else:
                        status, body = self._health(payload)
                elif method not in ("GET", "POST", "PATCH"):
                    status, body = 405, {"error": "Method not allowed."}
                elif not hmac.compare_digest(
                        headers.get("authorization", "").encode("utf-8"),
                        f"Bearer {self.token}".encode("ascii"),
                ):
                    status, body = 401, {"error": "Unauthorized."}
                else:
                    endpoint = parts.path + (f"?{parts.query}" if parts.query else "")
                    status, body = await self._proxy(method, endpoint, payload)
        except _HttpResponseReady:
            pass
        except asyncio.TimeoutError:
            status, body = 504, {"error": "API request timed out."}
        except asyncio.IncompleteReadError:
            status, body = 400, {"error": "Incomplete request."}
        except ConnectionError:
            status, body = 502, {"error": "Conversation connection lost; the request outcome may be unknown."}
        except (ProtocolError, UnicodeError, ValueError):
            status, body = 400, {"error": "Invalid request."}
        except Exception as error:
            print(f"Conversation gateway failed ({type(error).__name__})", file=sys.stderr)
            status, body = 502, {"error": "API request failed."}

        encoded = _json_bytes(body)
        reason = {
            200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
            405: "Method Not Allowed", 413: "Payload Too Large", 502: "Bad Gateway",
            504: "Gateway Timeout",
        }.get(status, "Error")
        try:
            writer.write(
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(encoded)}\r\n"
                "Connection: close\r\n\r\n".encode("ascii") + encoded
            )
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass

    def _health(self, payload):
        challenge = payload.get("challenge")
        if not isinstance(challenge, str) or not challenge or len(challenge) > 256:
            return 400, {"error": "Invalid challenge."}
        try:
            challenge_bytes = challenge.encode("ascii")
        except UnicodeEncodeError:
            return 400, {"error": "Invalid challenge."}
        pid = os.getpid()
        token = self.token.encode("ascii")
        proof = hmac.new(token, f"{pid}:".encode("ascii") + challenge_bytes, hashlib.sha256).hexdigest()
        project = os.path.normcase(str(self.project))
        project_proof = hmac.new(
            token, f"{pid}:".encode("ascii") + challenge_bytes + f":{project}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return 200, {"pid": pid, "proof": proof, "project_proof": project_proof}

    async def _proxy(self, method, endpoint, payload):
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.worker.publish(self._reply_to, {
                "type": "api", "channel_id": self.channel_id, "request_id": request_id,
                "task_id": self.worker.channels[self.channel_id].task_id,
                "method": method, "endpoint": endpoint, "payload": payload,
            })
            status, body = await asyncio.wait_for(future, API_TIMEOUT_SECONDS)
            if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
                return 502, {"error": "Invalid API response."}
            return status, body
        finally:
            self.pending.pop(request_id, None)

    @property
    def _reply_to(self):
        channel = self.worker.channels.get(self.channel_id)
        if channel is None:
            raise ConnectionError("worker channel closed")
        return channel.reply_to


class _HttpResponseReady(Exception):
    pass


class RabbitWorker:
    def __init__(self, worker_id, project, command, session_limit=5):
        if not WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker-id must contain only letters, digits, dot, underscore, or hyphen")
        if type(session_limit) is not int or not 1 <= session_limit <= 2147483647:
            raise ValueError("session-limit must be a positive integer no greater than 2147483647")
        self.worker_id = worker_id
        self.instance_id = str(uuid.uuid4())
        self.project = normalize_project(project)
        self.command = list(command or AGENT_COMMANDS["copilot"])
        if not self.command:
            raise ValueError("command must not be empty")
        self.session_limit = session_limit
        self.channels = {}
        self.seen_channel_ids = set()
        self.lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self.exchange = None
        self.broker_channel = None

    async def publish(self, routing_key, value):
        encoded = _json_bytes(value)
        if len(encoded) > MAX_MESSAGE_SIZE:
            raise ProtocolError("outgoing message exceeds 8 MiB")
        import aio_pika

        await self.exchange.publish(
            aio_pika.Message(
                body=encoded,
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
                timestamp=datetime.now(timezone.utc),
                expiration=timedelta(seconds=30),
            ),
            routing_key=routing_key,
            mandatory=True,
            timeout=10,
        )

    async def handle_message(self, message):
        async with self.delivery_lock:
            await self._handle_message(message, control=True)

    async def handle_session_message(self, message, channel_id):
        channel = self.channels.get(channel_id)
        if channel is None:
            return
        async with channel.delivery_lock:
            await self._handle_message(message, expected_channel=channel_id)

    async def _handle_message(self, message, *, control=False, expected_channel=None):
        value = None
        try:
            age = check_broker_metadata(message)
            if len(message.body) > MAX_MESSAGE_SIZE:
                raise ProtocolError("message exceeds 8 MiB")
            value = json.loads(message.body)
            if not isinstance(value, dict) or not isinstance(value.get("type"), str):
                raise ProtocolError("message must be a JSON object with a type")
            kind = value["type"]
            if kind == "open":
                if not control:
                    raise ProtocolError("open requires the worker control queue")
                if age > CHANNEL_IDLE_SECONDS:
                    raise ProtocolError("open message is older than 30 seconds")
                await self._open(value)
                return
            if control:
                raise ProtocolError("session messages require a session queue")
            channel_id = validate_channel_id(value.get("channel_id"))
            if channel_id != expected_channel:
                raise ProtocolError("message has the wrong session channel")
            channel = self.channels.get(channel_id)
            if channel is None:
                reply_to = message.reply_to or value.get("reply_to")
                if valid_server_queue(reply_to):
                    await self.publish(reply_to, {
                        "type": "error", "channel_id": channel_id, "error": "unknown channel_id",
                    })
                else:
                    print(f"Rejected message for unknown channel {channel_id}", file=sys.stderr)
                return
            channel.last_activity = time.monotonic()
            if kind == "data":
                try:
                    channel.incoming_seq = validate_data_sequence(value, channel.incoming_seq)
                except ProtocolError as error:
                    await self.publish(channel.reply_to, {
                        "type": "error", "channel_id": channel_id, "error": str(error),
                    })
                    await self._close(channel_id, notify=True)
                    return
                await self._write_data(channel, value)
            elif kind == "ping":
                await self.publish(channel.reply_to, {"type": "pong", "channel_id": channel_id})
            elif kind == "close":
                await self._close(channel_id, notify=True)
            elif kind == "api_result":
                await self._api_result(channel, value)
            else:
                raise ProtocolError("unknown message type")
        except Exception as error:
            channel_id = value.get("channel_id") if isinstance(value, dict) else None
            channel = self.channels.get(expected_channel) if expected_channel else None
            if channel:
                channel_id = expected_channel
            reply_to = channel.reply_to if channel else value.get("reply_to") if isinstance(value, dict) else None
            if valid_server_queue(reply_to) and isinstance(channel_id, str):
                try:
                    await self.publish(reply_to, {
                        "type": "error", "channel_id": channel_id,
                        "error": str(error) if isinstance(error, ProtocolError) else f"Worker failed ({type(error).__name__}).",
                    })
                except Exception as publish_error:
                    print(f"Worker error notification failed ({type(publish_error).__name__})", file=sys.stderr)
            if channel:
                await self._close(channel_id, notify=True)
            print(f"Rejected worker message ({type(error).__name__})", file=sys.stderr)

    async def _open(self, value):
        channel_id = None
        reply_to = value.get("reply_to")
        gateway = None
        connection_file = None
        image_directory = None
        process = None
        registered = False
        try:
            channel_id, reply_to, task_id = validate_open_message(value)
            if value.get("protocol") != 3:
                raise ProtocolError("worker protocol mismatch; refresh worker presence")
            if value.get("instance_id") != self.instance_id:
                await self.publish(reply_to, {
                    "type": "error", "channel_id": channel_id, "code": "instance",
                    "error": "worker instance mismatch; refresh worker presence",
                })
                return
            async with self.lock:
                try:
                    claim_channel(channel_id, self.seen_channel_ids, len(self.channels), self.session_limit)
                except ProtocolError as error:
                    if str(error) == "worker session limit reached":
                        await self.publish(reply_to, {
                            "type": "error", "channel_id": channel_id, "code": "capacity", "error": str(error),
                        })
                        return
                    raise
                gateway = LocalApiGateway(self, channel_id, self.project)
                port = await gateway.start()
                record = {
                    "application": "flamethrower", "pid": os.getpid(), "port": port,
                    "token": gateway.token,
                }
                file = tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="flamethrower-api-", suffix=".json",
                    delete=False,
                )
                connection_file = file.name
                with file:
                    json.dump(record, file)
                child_env = os.environ.copy()
                child_env.pop("FLAMETHROWER_RABBITMQ_URL", None)
                child_env["FLAMETHROWER_API_CONNECTION"] = connection_file
                source_root = str(Path(__file__).resolve().parent.parent)
                existing_path = child_env.get("PYTHONPATH")
                child_env["PYTHONPATH"] = (
                    source_root + os.pathsep + existing_path if existing_path else source_root
                )
                executable = shutil.which(self.command[0])
                if executable is None:
                    raise ValueError(f"ACP executable not found: {self.command[0]}")
                if os.name == "nt" and Path(executable).suffix.lower() in (".bat", ".cmd"):
                    raise ValueError("Use --command with a native ACP executable, such as copilot.exe or junie.exe, not a .cmd/.bat launcher.")
                process_options = (
                    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                    if os.name == "nt" else {"start_new_session": True}
                )
                image_directory = str(self.project / f".flamethrower-images-{uuid.uuid4().hex}")
                mcp_server = flamethrower_mcp_server(self.project, connection_file, image_directory)
                process = await asyncio.create_subprocess_exec(
                    executable, *agent_command_arguments(executable, self.command[1:], mcp_server),
                    cwd=str(self.project),
                    env=child_env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=MAX_MESSAGE_SIZE + 1,
                    **process_options,
                )
                channel = Channel(channel_id, reply_to, task_id, process, gateway, connection_file, mcp_server, image_directory)
                gateway.worker.channels[channel_id] = channel
                self.channels[channel_id] = channel
                registered = True
                channel.queue = await self.broker_channel.declare_queue("", exclusive=True, auto_delete=True)

                async def consume_session(message):
                    async with message.process(requeue=False):
                        await self.handle_session_message(message, channel_id)

                channel.consumer_tag = await channel.queue.consume(consume_session)
                channel.reader_task = asyncio.create_task(self._read_stdout(channel))
                channel.stderr_task = asyncio.create_task(self._drain_stderr(channel))
                channel.watchdog_task = asyncio.create_task(self._watchdog(channel))
            await self.publish(reply_to, {
                "type": "opened", "channel_id": channel_id, "session_queue": channel.queue.name,
            })
            channel.ready_event.set()
        except BaseException as error:
            if registered and channel_id in self.channels:
                await self._close(channel_id, notify=False)
            elif gateway is not None:
                await gateway.close()
                if process is not None and process.returncode is None:
                    await stop_process(process)
                if connection_file:
                    try:
                        os.unlink(connection_file)
                    except OSError as cleanup_error:
                        print(f"Gateway configuration cleanup failed ({type(cleanup_error).__name__})", file=sys.stderr)
                if image_directory:
                    try:
                        shutil.rmtree(image_directory)
                    except FileNotFoundError:
                        pass
                    except OSError as cleanup_error:
                        print(f"Image staging cleanup failed ({type(cleanup_error).__name__})", file=sys.stderr)
            if isinstance(error, asyncio.CancelledError):
                raise
            if reply_to and valid_server_queue(reply_to) and isinstance(channel_id, str):
                try:
                    await self.publish(reply_to, {
                        "type": "error", "channel_id": channel_id, "error": str(error),
                    })
                except Exception as publish_error:
                    print(f"Worker startup notification failed ({type(publish_error).__name__})", file=sys.stderr)
            print(f"Could not open worker channel ({type(error).__name__})", file=sys.stderr)

    async def _write_data(self, channel, value):
        encoded = value.get("payload")
        if not isinstance(encoded, str):
            raise ProtocolError("data payload must be base64 text")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ProtocolError("data payload is not valid base64") from error
        if len(raw) > MAX_MESSAGE_SIZE:
            raise ProtocolError("ACP payload exceeds 8 MiB")
        channel.input_buffer.extend(raw)
        if len(channel.input_buffer) > MAX_MESSAGE_SIZE:
            raise ProtocolError("incomplete ACP frame exceeds 8 MiB")
        split_at = channel.input_buffer.rfind(b"\n")
        if split_at < 0:
            return
        frames = bytes(channel.input_buffer[:split_at + 1])
        del channel.input_buffer[:split_at + 1]
        transformed = rewrite_acp_frames(frames, self.project, channel.mcp_server)
        channel.process.stdin.write(transformed)
        await asyncio.wait_for(channel.process.stdin.drain(), API_TIMEOUT_SECONDS)

    async def _read_stdout(self, channel):
        try:
            await channel.ready_event.wait()
            while True:
                frame = await channel.process.stdout.readline()
                if not frame:
                    code = await channel.process.wait()
                    print(
                        f"ACP process exited for channel {channel.channel_id} (code {code}; "
                        f"{len(channel.stderr_tail)} stderr bytes captured).",
                        file=sys.stderr,
                    )
                    break
                if len(frame) > MAX_MESSAGE_SIZE:
                    raise ProtocolError("ACP response frame exceeds 8 MiB")
                await self.publish(channel.reply_to, {
                    "type": "data", "channel_id": channel.channel_id,
                    "seq": channel.outgoing_seq,
                    "payload": base64.b64encode(frame).decode("ascii"),
                })
                channel.outgoing_seq += 1
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"ACP output stopped for channel {channel.channel_id} ({type(error).__name__})", file=sys.stderr)
        finally:
            await self._close(channel.channel_id, notify=True)

    async def _drain_stderr(self, channel):
        try:
            while data := await channel.process.stderr.read(4096):
                channel.stderr_tail.extend(data)
                del channel.stderr_tail[:-4096]
        except asyncio.CancelledError:
            raise
        except OSError as error:
            print(f"ACP stderr capture failed ({type(error).__name__})", file=sys.stderr)

    async def _watchdog(self, channel):
        try:
            while True:
                await asyncio.sleep(1)
                if time.monotonic() - channel.last_activity >= CHANNEL_IDLE_SECONDS:
                    await self._close(channel.channel_id, notify=True)
                    return
        except asyncio.CancelledError:
            pass

    async def _api_result(self, channel, value):
        request_id = value.get("request_id")
        if not isinstance(request_id, str):
            raise ProtocolError("api_result requires request_id")
        try:
            if str(uuid.UUID(request_id)) != request_id.lower():
                raise ValueError
        except ValueError as error:
            raise ProtocolError("api_result request_id must be a UUID") from error
        await channel.gateway.resolve(request_id, value.get("status"), value.get("body"))

    async def _close(self, channel_id, *, notify):
        channel = self.channels.get(channel_id)
        if channel is None or channel.closing:
            return
        channel.closing = True
        current = asyncio.current_task()
        for task in (channel.watchdog_task, channel.reader_task, channel.stderr_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        tasks = [
            task for task in (channel.watchdog_task, channel.reader_task, channel.stderr_task)
            if task is not None and task is not current
        ]
        try:
            if channel.queue is not None and channel.consumer_tag is not None:
                try:
                    await channel.queue.cancel(channel.consumer_tag)
                except Exception as error:
                    print(f"Session queue cleanup failed ({type(error).__name__})", file=sys.stderr)
            if channel.queue is not None and channel.consumer_tag is None:
                try:
                    await channel.queue.delete(if_unused=False, if_empty=False)
                except Exception as error:
                    print(f"Session queue deletion failed ({type(error).__name__})", file=sys.stderr)
            await stop_process(channel.process)
        finally:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await channel.gateway.close()
            if channel.image_directory:
                try:
                    shutil.rmtree(channel.image_directory)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    print(f"Image staging cleanup failed ({type(error).__name__})", file=sys.stderr)
            try:
                os.unlink(channel.connection_file)
            except OSError as error:
                print(f"Gateway configuration cleanup failed ({type(error).__name__})", file=sys.stderr)
            if channel.process.returncode is not None:
                self.channels.pop(channel_id, None)
        if notify:
            try:
                await self.publish(channel.reply_to, {
                    "type": "closed", "channel_id": channel_id,
                })
            except Exception as error:
                print(
                    f"Could not notify host that channel {channel_id} closed "
                    f"({type(error).__name__})",
                    file=sys.stderr,
                )


async def run_worker(worker_id, project, command, session_limit=5, permission_judge=None):
    url = os.environ.get("FLAMETHROWER_RABBITMQ_URL")
    if not url:
        raise ValueError("FLAMETHROWER_RABBITMQ_URL is required")
    import aio_pika

    worker = RabbitWorker(worker_id, project, command, session_limit)
    if permission_judge is None:
        permission_judge = worker_permission_judge_enabled(worker.command)
    try:
        metadata = collect_presence_metadata(worker)
        encode_heartbeat(worker.worker_id, worker.instance_id, metadata, session_limit=worker.session_limit)
    except Exception as error:
        logger.error(
            "Worker presence metadata validation failed (%s); startup aborted.",
            type(error).__name__,
        )
        raise ValueError("Worker presence metadata validation failed; startup aborted.") from None
    connection = await aio_pika.connect(url)
    try:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        worker.broker_channel = channel
        await channel.set_qos(prefetch_count=16)
        queue = await channel.declare_queue(
            f"flamethrower.worker.{worker_id}",
            durable=False,
            exclusive=True,
            auto_delete=True,
        )
        worker.exchange = channel.default_exchange
        presence_exchange = await channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=False)
        judge = None
        if permission_judge:
            from .permission_judge import consume_judgments

            try:
                judge_channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
                await judge_channel.set_qos(prefetch_count=1)
            except (OSError, aio_pika.exceptions.AMQPException) as error:
                logger.error("Permission judge unavailable (%s); worker sessions remain available.", type(error).__name__)
            else:
                judge = asyncio.create_task(consume_judgments(judge_channel))

                def report_judge_failure(task):
                    if not task.cancelled() and task.exception() is not None:
                        logger.error(
                            "Permission judge stopped (%s); worker sessions remain available.",
                            type(task.exception()).__name__,
                        )

                judge.add_done_callback(report_judge_failure)

        async def consume():
            async with queue.iterator() as messages:
                print(f"Rabbit worker {worker_id} ready", file=sys.stderr, flush=True)
                async for message in messages:
                    async with message.process(requeue=False):
                        await worker.handle_message(message)

        consumer = asyncio.create_task(consume())
        heartbeat = asyncio.create_task(
            publish_heartbeats(presence_exchange, worker_id, worker.instance_id, metadata, session_limit=worker.session_limit),
        )
        try:
            await asyncio.wait((consumer, heartbeat, connection.closed()), return_when=asyncio.FIRST_COMPLETED)
            if consumer.done():
                await consumer
            if heartbeat.done():
                await heartbeat
            raise ConnectionError("RabbitMQ connection closed; restart the worker after inspecting interrupted work.")
        finally:
            consumer.cancel()
            heartbeat.cancel()
            if judge:
                judge.cancel()
            await asyncio.gather(*(task for task in (consumer, heartbeat, judge) if task), return_exceptions=True)
    finally:
        try:
            results = await asyncio.gather(
                *(worker._close(channel_id, notify=False) for channel_id in list(worker.channels)),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    print(f"Worker session cleanup failed ({type(result).__name__}); inspect child processes.", file=sys.stderr)
        finally:
            await connection.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Run a local ACP agent worker over RabbitMQ.")
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--session-limit", type=int, default=5)
    agent = parser.add_mutually_exclusive_group()
    agent.add_argument("--agent", choices=AGENT_COMMANDS, default="copilot", help="ACP agent to run (default: copilot).")
    agent.add_argument("--command", nargs=argparse.REMAINDER, help="Custom ACP executable and arguments; must be last.")
    args = parser.parse_args(argv)
    if not 1 <= args.session_limit <= 2147483647:
        parser.error("--session-limit must be a positive integer no greater than 2147483647")
    if args.command is not None and not args.command:
        parser.error("--command requires an ACP executable")
    if args.command is None:
        args.command = list(AGENT_COMMANDS[args.agent])
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        asyncio.run(run_worker(args.worker_id, args.project, args.command, args.session_limit))
    except KeyboardInterrupt:
        return
    except Exception as error:
        print(f"Rabbit worker failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
