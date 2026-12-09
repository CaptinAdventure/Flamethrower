"""Worker presence messages, independent of the launcher and Django."""

import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

EXCHANGE = "flamethrower.worker.presence"
ROUTING_KEY = "worker.heartbeat"
INTERVAL = 5
TIMEOUT = 20
MAX_BODY = 512
WORKER_ID_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}\Z")


def decode_heartbeat(body):
    if not isinstance(body, bytes) or len(body) > MAX_BODY:
        raise ValueError("Invalid heartbeat size.")
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate heartbeat field.")
            result[key] = value
        return result
    try:
        data = json.loads(body, object_pairs_hook=unique_pairs)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid heartbeat JSON.") from error
    if not isinstance(data, dict) or set(data) != {"worker_id", "instance_id", "version"}:
        raise ValueError("Invalid heartbeat fields.")
    if not isinstance(data["worker_id"], str) or not WORKER_ID_RE.fullmatch(data["worker_id"]):
        raise ValueError("Invalid worker ID.")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("Unsupported heartbeat version.")
    try:
        instance = uuid.UUID(data["instance_id"])
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError("Invalid instance ID.") from error
    if str(instance) != data["instance_id"] or instance.version != 4:
        raise ValueError("Invalid instance ID.")
    return data


async def publish_heartbeats(exchange, worker_id, instance_id):
    import aio_pika

    body = json.dumps({
        "worker_id": worker_id, "instance_id": instance_id, "version": 1,
    }, separators=(",", ":")).encode("utf-8")
    decode_heartbeat(body)
    while True:
        await exchange.publish(
            aio_pika.Message(
                body, content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
                timestamp=datetime.now(timezone.utc), expiration=timedelta(seconds=TIMEOUT),
            ),
            routing_key=ROUTING_KEY, mandatory=False, timeout=10,
        )
        await asyncio.sleep(INTERVAL)
