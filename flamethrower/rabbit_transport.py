"""Non-replaying ACP byte streams over isolated RabbitMQ session queues."""

import acp
import aio_pika
import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

from .presence_protocol import WORKER_ID_RE

logger = logging.getLogger(__name__)
MAX_MESSAGE = 8 * 1024 * 1024
SESSION_QUEUE = re.compile(r"amq\.gen-[A-Za-z0-9_-]+\Z")


class WorkerUnavailableBeforeStart(ConnectionError):
    pass


class WorkerCapacityUnavailable(WorkerUnavailableBeforeStart):
    pass


def worker_queue(worker_id):
    if not isinstance(worker_id, str) or not WORKER_ID_RE.fullmatch(worker_id):
        raise ValueError("Worker IDs must be 1-64 letters, digits, dots, underscores or hyphens.")
    return f"flamethrower.worker.{worker_id}"


def broker_url():
    url = os.environ.get("FLAMETHROWER_RABBITMQ_URL", "")
    if not url.startswith(("amqp://", "amqps://")):
        raise ValueError("Set FLAMETHROWER_RABBITMQ_URL to the broker's amqp(s) URL.")
    return url


class RabbitACPTransport:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def send(self, message):
        self.writer.write((json.dumps(message) + "\n").encode("utf-8"))
        await self.writer.drain()

    async def receive(self):
        line = await self.reader.readline()
        if not line:
            return None
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ValueError("Worker ACP message must be an object.")
        return message

    async def close(self):
        self.writer.close()
        await self.writer.wait_closed()


def connect_worker(client, reader, writer, **kwargs):
    return acp.connect_to_agent(client, RabbitACPTransport(reader, writer), **kwargs)


class RabbitWriter:
    def __init__(self, connection, channel, queue, destination, api_handler):
        self.connection = connection
        self.channel = channel
        self.queue = queue
        self.destination = destination
        self.api_handler = api_handler
        self.channel_id = str(uuid.uuid4())
        self.reader = asyncio.StreamReader(limit=MAX_MESSAGE)
        self.opened = asyncio.get_running_loop().create_future()
        self.pending = asyncio.Queue(maxsize=128)
        self.closing = False
        self.last_seen = time.monotonic()
        self.sent_sequence = 0
        self.received_sequence = 0
        self.sender = None
        self.heartbeat = None
        self.cleanup = None
        self.closed_event = asyncio.Event()
        self.worker_closed = asyncio.Event()

    async def publish(self, message):
        body = json.dumps({**message, "channel_id": self.channel_id}).encode("utf-8")
        if len(body) > MAX_MESSAGE:
            raise ValueError("RabbitMQ message exceeds 8 MiB.")
        await self.channel.default_exchange.publish(
            aio_pika.Message(
                body=body, content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
                timestamp=datetime.now(timezone.utc), expiration=timedelta(seconds=30),
            ),
            routing_key=self.destination, mandatory=True, timeout=10,
        )

    async def consume(self, message):
        async with message.process(requeue=False):
            try:
                if len(message.body) > MAX_MESSAGE:
                    raise ValueError("Oversized worker message.")
                data = json.loads(message.body)
                if not isinstance(data, dict) or data.get("channel_id") != self.channel_id:
                    raise ValueError("Worker message has the wrong channel.")
                self.last_seen = time.monotonic()
                kind = data.get("type")
                if kind == "opened":
                    if self.opened.done():
                        raise ValueError("Worker sent a duplicate session open confirmation.")
                    destination = data.get("session_queue")
                    if not isinstance(destination, str) or not SESSION_QUEUE.fullmatch(destination):
                        raise ValueError("Worker did not provide a valid session queue.")
                    self.destination = destination
                    if not self.opened.done():
                        self.opened.set_result(None)
                elif kind == "data":
                    if type(data.get("seq")) is not int or data["seq"] != self.received_sequence:
                        raise ValueError("Worker ACP sequence mismatch; inspect before retrying.")
                    self.received_sequence += 1
                    self.reader.feed_data(base64.b64decode(data["payload"], validate=True))
                elif kind == "api":
                    if self.api_handler is None:
                        status, body = 403, {"error": "No task conversation is attached to this connection."}
                    else:
                        status, body = await self.api_handler(data)
                    await self.publish({
                        "type": "api_result", "request_id": data["request_id"],
                        "status": status, "body": body,
                    })
                elif kind == "closed":
                    self.worker_closed.set()
                    if not self.closing:
                        raise ConnectionError("Worker session closed; outcome is unverified.")
                elif kind == "error":
                    if data.get("code") == "capacity" and not self.opened.done():
                        raise WorkerCapacityUnavailable("Worker session limit reached before starting the session.")
                    if data.get("code") == "instance" and not self.opened.done():
                        raise WorkerUnavailableBeforeStart("Worker restarted; waiting for current worker presence.")
                    raise ConnectionError(data.get("error") or "Worker session closed; outcome is unverified.")
                elif kind != "pong":
                    raise ValueError("Unknown worker message type.")
            except WorkerUnavailableBeforeStart as error:
                self.fail(error)
            except Exception as error:
                logger.exception("RabbitMQ worker message failed")
                self.fail(error)

    def fail(self, error):
        if not self.opened.done():
            self.opened.set_exception(error if isinstance(error, WorkerUnavailableBeforeStart) else ConnectionError(str(error)))
        if not self.reader.at_eof():
            self.reader.set_exception(ConnectionError(str(error)))
        self.close()

    def broker_closed(self, sender, error=None):
        if not self.closing:
            self.fail(ConnectionError("RabbitMQ connection lost; inspect the run before retrying."))

    def write(self, data):
        if self.closing:
            raise ConnectionError("RabbitMQ ACP connection is closed.")
        try:
            self.pending.put_nowait(bytes(data))
        except asyncio.QueueFull as error:
            self.fail(ConnectionError("Worker send buffer is full; run interrupted."))
            raise ConnectionError("Worker send buffer is full.") from error

    async def drain(self):
        if self.closing:
            raise ConnectionError("RabbitMQ ACP connection is closed.")
        joined = asyncio.create_task(self.pending.join())
        closed = asyncio.create_task(self.closed_event.wait())
        try:
            await asyncio.wait((joined, closed), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (joined, closed):
                task.cancel()
            await asyncio.gather(joined, closed, return_exceptions=True)
        if self.reader.exception():
            raise self.reader.exception()
        if self.closing:
            raise ConnectionError("RabbitMQ ACP connection is closed.")

    def is_closing(self):
        return self.closing

    async def send_loop(self):
        try:
            while True:
                data = await self.pending.get()
                try:
                    await self.publish({
                        "type": "data", "seq": self.sent_sequence,
                        "payload": base64.b64encode(data).decode("ascii"),
                    })
                    self.sent_sequence += 1
                finally:
                    self.pending.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.fail(error)
        finally:
            while not self.pending.empty():
                self.pending.get_nowait()
                self.pending.task_done()

    async def watch_worker(self):
        try:
            while True:
                await asyncio.sleep(5)
                if time.monotonic() - self.last_seen > 20:
                    raise ConnectionError("Worker heartbeat lost; inspect the run before retrying.")
                await self.publish({"type": "ping"})
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.fail(error)

    def close(self):
        if not self.closing:
            self.closing = True
            self.closed_event.set()
            self.cleanup = asyncio.create_task(self.finish())

    async def finish(self):
        for task in (self.sender, self.heartbeat):
            if task:
                task.cancel()
        await asyncio.gather(*(task for task in (self.sender, self.heartbeat) if task), return_exceptions=True)
        try:
            if (
                    not self.connection.is_closed and not self.worker_closed.is_set()
                    and self.opened.done() and not self.opened.cancelled() and self.opened.exception() is None
            ):
                await self.publish({"type": "close"})
                await asyncio.wait_for(self.worker_closed.wait(), timeout=10)
        except Exception:
            logger.warning("Worker close could not be delivered; remote outcome is unverified.")
        finally:
            try:
                await self.connection.close()
            finally:
                if not self.reader.at_eof():
                    self.reader.feed_eof()

    async def wait_closed(self):
        if self.cleanup:
            await self.cleanup


async def open_worker(worker_id, *, instance_id, task_id=None, api_handler=None):
    destination = worker_queue(worker_id)
    connection = await aio_pika.connect(broker_url(), timeout=10)
    writer = None
    try:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        await channel.set_qos(prefetch_count=16)
        queue = await channel.declare_queue("", exclusive=True, auto_delete=True)
        writer = RabbitWriter(connection, channel, queue, destination, api_handler)
        connection.close_callbacks.add(writer.broker_closed)
        await queue.consume(writer.consume)
        await writer.publish({
            "type": "open", "protocol": 3, "instance_id": str(instance_id),
            "reply_to": queue.name, "task_id": task_id,
        })
        await asyncio.wait_for(asyncio.shield(writer.opened), timeout=15)
        writer.sender = asyncio.create_task(writer.send_loop())
        writer.heartbeat = asyncio.create_task(writer.watch_worker())
        return writer.reader, writer
    except BaseException:
        if writer:
            writer.close()
            await writer.wait_closed()
            if writer.opened.done() and not writer.opened.cancelled():
                writer.opened.exception()
        else:
            await connection.close()
        raise
