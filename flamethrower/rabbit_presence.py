"""Launcher-side RabbitMQ presence listener."""

import aio_pika
import asyncio
import logging
import threading
from asgiref.sync import sync_to_async
from datetime import timedelta
from django.db import close_old_connections
from django.utils import timezone

from .presence_protocol import EXCHANGE, ROUTING_KEY, TIMEOUT, decode_heartbeat
from .rabbit_transport import broker_url

logger = logging.getLogger(__name__)
_healthy = threading.Event()


def discovery_available():
    return _healthy.is_set()


def _record(data, seen):
    from tasks.models import WorkerPresence
    close_old_connections()
    try:
        values = {
            "instance_id": data["instance_id"],
            "version": data["version"],
            "last_seen": seen,
            "session_limit": data["session_limit"],
            "os": data["os"],
            "hostname": data["hostname"],
            "project_folder": data["project_folder"],
        }
        _, created = WorkerPresence.objects.get_or_create(
            worker_id=data["worker_id"],
            defaults=values,
        )
        if not created:
            WorkerPresence.objects.filter(
                worker_id=data["worker_id"], last_seen__lt=seen,
            ).update(**values)
    finally:
        close_old_connections()


async def _consume(queue, ready):
    async with queue.iterator() as messages:
        ready.set()
        async for message in messages:
            async with message.process(requeue=False):
                try:
                    data = decode_heartbeat(message.body)
                    seen = message.timestamp
                    now = timezone.now()
                    if seen is None or timezone.is_naive(seen) or not now - timedelta(seconds=TIMEOUT) <= seen <= now + timedelta(seconds=5):
                        raise ValueError("Expired or invalid heartbeat timestamp.")
                except (ValueError, TypeError, OverflowError):
                    logger.warning("Discarded invalid worker heartbeat.")
                    continue
                await sync_to_async(_record, thread_sensitive=True)(data, min(seen, now))


async def _listen(stop):
    while not stop.is_set():
        connection = None
        consumer = None
        try:
            connection = await aio_pika.connect(broker_url(), timeout=5)
            channel = await asyncio.wait_for(connection.channel(), timeout=10)
            exchange = await asyncio.wait_for(
                channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=False), timeout=10,
            )
            queue = await asyncio.wait_for(
                channel.declare_queue("", exclusive=True, auto_delete=True, arguments={"x-message-ttl": TIMEOUT * 1000}),
                timeout=10,
            )
            await asyncio.wait_for(queue.bind(exchange, routing_key=ROUTING_KEY), timeout=10)
            ready = asyncio.Event()
            consumer = asyncio.create_task(_consume(queue, ready))
            started = asyncio.create_task(ready.wait())
            done, _ = await asyncio.wait((consumer, started), timeout=10, return_when=asyncio.FIRST_COMPLETED)
            if started not in done:
                started.cancel()
                await asyncio.gather(started, return_exceptions=True)
                if consumer.done():
                    await consumer
                raise ConnectionError("Presence consumer did not start.")
            _healthy.set()
            while not stop.is_set() and not consumer.done() and not connection.is_closed and not channel.is_closed:
                await asyncio.sleep(0.5)
            if consumer.done():
                await consumer
                raise ConnectionError("Presence consumer stopped.")
            if not stop.is_set():
                raise ConnectionError("Presence broker connection closed.")
        except Exception as error:
            logger.error("Worker discovery unavailable (%s); retrying.", type(error).__name__)
        finally:
            _healthy.clear()
            if consumer:
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
            if connection:
                try:
                    await asyncio.wait_for(connection.close(), timeout=5)
                except Exception as error:
                    logger.error("Worker discovery connection cleanup failed (%s).", type(error).__name__)
        for _ in range(5):
            if stop.is_set():
                break
            await asyncio.sleep(1)


def start_presence_listener():
    stop = threading.Event()

    def run():
        try:
            asyncio.run(_listen(stop))
        finally:
            _healthy.clear()

    thread = threading.Thread(target=run, name="worker-presence", daemon=True)
    thread.start()
    return stop, thread
