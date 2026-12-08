import asyncio


async def open_test_worker(worker_id, *, task_id=None, api_handler=None):
    if not worker_id.startswith("test-"):
        raise ValueError(f"Unsupported test worker ID: {worker_id}")
    port = int(worker_id.removeprefix("test-"))
    return await asyncio.open_connection("127.0.0.1", port)
