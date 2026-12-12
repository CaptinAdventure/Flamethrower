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
MAX_BODY = 1024 * 1024
MAX_OS_BYTES = 64
MAX_HOSTNAME_BYTES = 1024
MAX_PROJECT_FOLDER_BYTES = 128 * 1024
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
        text = body.decode("utf-8", errors="strict")
        data = json.loads(text, object_pairs_hook=unique_pairs)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid heartbeat JSON.") from error
    fields = {
        "worker_id", "instance_id", "version", "os", "hostname", "project_folder", "session_limit",
    }
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("Invalid heartbeat fields.")

    if not isinstance(data["worker_id"], str) or not WORKER_ID_RE.fullmatch(data["worker_id"]):
        raise ValueError("Invalid worker ID.")
    if type(data["version"]) is not int or data["version"] != 3:
        raise ValueError("Unsupported heartbeat version.")
    if type(data["session_limit"]) is not int or not 1 <= data["session_limit"] <= 2147483647:
        raise ValueError("Invalid worker session limit.")

    try:
        instance = uuid.UUID(data["instance_id"])
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError("Invalid instance ID.") from error
    if str(instance) != data["instance_id"] or instance.version != 4:
        raise ValueError("Invalid instance ID.")

    for field, limit in (
            ("os", MAX_OS_BYTES),
            ("hostname", MAX_HOSTNAME_BYTES),
            ("project_folder", MAX_PROJECT_FOLDER_BYTES),
    ):
        value = data[field]
        if not isinstance(value, str) or not value:
            raise ValueError(f"Invalid {field}.")
        try:
            encoded = value.encode("utf-8", errors="strict")
        except UnicodeError as error:
            raise ValueError(f"Invalid {field} encoding.") from error
        if len(encoded) > limit:
            raise ValueError(f"{field} exceeds its size limit.")

    return data


def encode_heartbeat(worker_id, instance_id, metadata, *, session_limit):
    if not isinstance(metadata, dict) or set(metadata) != {"os", "hostname", "project_folder"}:
        raise ValueError("Invalid heartbeat metadata fields.")
    data = {
        "worker_id": worker_id,
        "instance_id": instance_id,
        "version": 3,
        **metadata,
        "session_limit": session_limit,
    }
    try:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Could not encode heartbeat.") from error
    decode_heartbeat(body)
    return body


async def publish_heartbeats(exchange, worker_id, instance_id, metadata, *, session_limit):
    import aio_pika

    body = encode_heartbeat(worker_id, instance_id, metadata, session_limit=session_limit)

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
