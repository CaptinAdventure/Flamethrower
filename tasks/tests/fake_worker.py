import asyncio


async def open_test_worker(worker_id, *, instance_id=None, task_id=None, api_handler=None):
    if not worker_id.startswith("test-"):
        raise ValueError(f"Unsupported test worker ID: {worker_id}")
    port = int(worker_id.removeprefix("test-"))
    return await asyncio.open_connection("127.0.0.1", port)


def register_test_presence(endpoint, limit=5):
    import uuid
    from django.utils import timezone
    from ..models import WorkerPresence

    presence, _ = WorkerPresence.objects.update_or_create(
        worker_id=endpoint.worker_id,
        defaults={"instance_id": uuid.uuid4(), "version": 3, "session_limit": limit, "last_seen": timezone.now()},
    )
    return presence
