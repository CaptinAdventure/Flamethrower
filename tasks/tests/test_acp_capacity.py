import asyncio
import json
import socketserver
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from django.db import IntegrityError, OperationalError, close_old_connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from threading import Barrier, Thread, get_ident
from unittest.mock import patch

from .fake_worker import open_test_worker, register_test_presence
from ..acp import AcpUnavailable, create_run, endpoint_status
from ..agent import run_agent
from ..agent_scheduler import claim_next_run
from ..forms import AcpEndpointForm
from ..models import AcpEndpoint, AgentRun, Task


class AcpCapacityTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Primary", worker_id="test-12345", session_limit=1)
        register_test_presence(self.endpoint)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)

    def task(self, endpoint=None):
        values = {}
        if endpoint:
            values = {"selected_acp_endpoint": endpoint}
        return Task.objects.create(title="Task", request="Request", stage=Task.Stage.DEVELOPER, **values)

    def start(self, task):
        return create_run(task, stage=task.stage, task_version=task.version, request_snapshot="r", plan_snapshot="p")

    def test_default_capacity_and_automatic_fallback(self):
        self.assertEqual(AcpEndpoint._meta.get_field("session_limit").default, 5)
        backup = AcpEndpoint.objects.create(name="Backup", worker_id="test-12346", priority=2, session_limit=1)
        register_test_presence(backup)
        runs = [self.start(self.task()) for _ in range(3)]
        self.assertTrue(all(run.acp_endpoint_id is None for run in runs))
        claimed = [claim_next_run() for _ in range(2)]
        self.assertEqual(claimed[0].acp_endpoint, self.endpoint)
        self.assertEqual(claimed[1].acp_endpoint, backup)
        self.assertIsNone(claim_next_run())

    def test_waiting_and_interrupted_reserve_capacity_until_resolved(self):
        self.endpoint.session_limit = 2
        self.endpoint.save(update_fields=["session_limit"])
        first = self.start(self.task(self.endpoint))
        self.assertEqual(claim_next_run().pk, first.pk)
        first.status = AgentRun.Status.WAITING_ANSWER
        first.save(update_fields=["status"])
        second = self.start(self.task(self.endpoint))
        self.assertEqual(claim_next_run().pk, second.pk)
        second.status = AgentRun.Status.INTERRUPTED
        second.save(update_fields=["status"])
        waiting_task = self.task(self.endpoint)
        self.assertEqual(endpoint_status(self.endpoint, 2), "Busy")
        waiting = self.start(waiting_task)
        self.assertIsNone(claim_next_run())
        first.status = AgentRun.Status.COMPLETED
        first.save(update_fields=["status"])
        self.assertEqual(claim_next_run().pk, waiting.pk)

    def test_reducing_limit_preserves_runs_and_blocks_new_ones(self):
        self.endpoint.session_limit = 3
        self.endpoint.save(update_fields=["session_limit"])
        runs = [self.start(self.task(self.endpoint)) for _ in range(3)]
        for run in runs:
            self.assertEqual(claim_next_run().pk, run.pk)
        self.endpoint.session_limit = 1
        self.endpoint.save(update_fields=["session_limit"])
        waiting = self.task(self.endpoint)
        queued = self.start(waiting)
        self.assertIsNone(claim_next_run())
        AgentRun.objects.filter(pk__in=[run.pk for run in runs]).update(status=AgentRun.Status.COMPLETED)
        self.assertEqual(claim_next_run().pk, queued.pk)

    def test_cannot_start_a_second_active_run_for_the_same_task(self):
        task = self.task()
        self.start(task)
        with self.assertRaisesMessage(AcpUnavailable, "already has an active run"):
            self.start(task)

    def test_worker_limit_caps_dispatch_and_old_or_stale_presence_waits(self):
        self.endpoint.session_limit = 5
        self.endpoint.save(update_fields=["session_limit"])
        presence = self.endpoint.worker_id
        from ..models import WorkerPresence

        worker = WorkerPresence.objects.get(worker_id=presence)
        worker.session_limit = 2
        worker.save(update_fields=["session_limit"])
        runs = [self.start(self.task(self.endpoint)) for _ in range(3)]
        self.assertEqual([claim_next_run().pk, claim_next_run().pk], [runs[0].pk, runs[1].pk])
        self.assertIsNone(claim_next_run())
        AgentRun.objects.filter(pk__in=[runs[0].pk, runs[1].pk]).update(status=AgentRun.Status.COMPLETED)
        worker.version = 2
        worker.save(update_fields=["version"])
        self.assertIsNone(claim_next_run())
        worker.version = 3
        worker.last_seen = timezone.now() - timedelta(seconds=21)
        worker.save(update_fields=["version", "last_seen"])
        self.assertIsNone(claim_next_run())
        worker.last_seen = timezone.now()
        worker.save(update_fields=["last_seen"])
        self.assertEqual(claim_next_run().pk, runs[2].pk)

    def test_capacity_refusal_requeues_without_pausing_or_marking_worker_broken(self):
        from asgiref.sync import async_to_sync
        from unittest.mock import AsyncMock
        from flamethrower.rabbit_transport import WorkerCapacityUnavailable
        from ..agent import run_agent

        task = self.task(self.endpoint)
        run = self.start(task)
        run = claim_next_run()
        with patch("tasks.agent.open_worker", new=AsyncMock(side_effect=WorkerCapacityUnavailable("full"))):
            async_to_sync(run_agent)(run.pk, run.initial_prompt, self.endpoint.pk, run.stage)
        run.refresh_from_db()
        task.refresh_from_db()
        self.endpoint.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.PENDING)
        self.assertGreater(run.dispatch_after, timezone.now())
        self.assertEqual(task.automatic_pause_reason, "")
        self.assertEqual(self.endpoint.last_error, "")
        self.assertIsNone(claim_next_run())
        AgentRun.objects.filter(pk=run.pk).update(dispatch_after=timezone.now() - timedelta(seconds=1))
        self.assertEqual(claim_next_run().pk, run.pk)

    def test_changed_presence_before_open_requeues_without_starting(self):
        import uuid
        from asgiref.sync import async_to_sync
        from unittest.mock import AsyncMock
        from ..models import WorkerPresence

        task = self.task(self.endpoint)
        run = self.start(task)
        run = claim_next_run()
        WorkerPresence.objects.filter(worker_id=self.endpoint.worker_id).update(instance_id=uuid.uuid4())
        with patch("tasks.agent.open_worker", new=AsyncMock()) as open_worker:
            async_to_sync(run_agent)(run.pk, run.initial_prompt, self.endpoint.pk, run.stage)
        open_worker.assert_not_awaited()
        run.refresh_from_db()
        self.endpoint.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.PENDING)
        self.assertIn("Worker restarted", run.error)
        self.assertEqual(self.endpoint.last_error, "")

    def test_uncertain_open_failure_is_not_replayed(self):
        from asgiref.sync import async_to_sync
        from unittest.mock import AsyncMock

        run = self.start(self.task(self.endpoint))
        run = claim_next_run()
        with patch("tasks.agent.open_worker", new=AsyncMock(side_effect=TimeoutError("open timed out"))):
            with self.assertLogs("tasks.agent", level="ERROR"):
                async_to_sync(run_agent)(run.pk, run.initial_prompt, self.endpoint.pk, run.stage)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertIsNone(claim_next_run())

    def test_pending_run_explains_upgrade_and_endpoint_shows_effective_capacity(self):
        from ..models import WorkerPresence

        self.endpoint.session_limit = 5
        self.endpoint.save(update_fields=["session_limit"])
        worker = WorkerPresence.objects.get(worker_id=self.endpoint.worker_id)
        worker.session_limit = 2
        worker.save(update_fields=["session_limit"])
        page = self.client.get(reverse("acp_list"))
        self.assertContains(
            page, f'<a href="{reverse("acp_detail", args=[self.endpoint.pk])}">Primary</a>', html=True,
        )
        page = self.client.get(reverse("acp_detail", args=[self.endpoint.pk]))
        self.assertContains(page, "5 configured")
        self.assertContains(page, "2 worker limit")
        self.assertContains(page, "<p><strong>Sessions:</strong> 0 reserved / 2 effective · 5 configured · 2 worker limit</p>", html=True)
        worker.version = 2
        worker.session_limit = None
        worker.save(update_fields=["version", "session_limit"])
        task = self.task(self.endpoint)
        self.start(task)
        page = self.client.get(reverse("task_detail", args=[task.pk]))
        self.assertContains(page, "Worker upgrade required")
        self.assertIsNone(claim_next_run())
        with patch("flamethrower.rabbit_presence.discovery_available", return_value=False):
            self.assertContains(self.client.get(reverse("task_detail", args=[task.pk])), "Worker discovery unavailable")

    def test_limit_form_and_database_require_a_positive_value(self):
        values = {"name": "ACP", "worker_id": "test-form", "priority": 1, "session_limit": 0}
        form = AcpEndpointForm(values)
        self.assertFalse(form.is_valid())
        self.assertIn("session_limit", form.errors)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AcpEndpoint.objects.filter(pk=self.endpoint.pk).update(session_limit=0)
        values["session_limit"] = 1
        form = AcpEndpointForm(values, instance=self.endpoint)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.endpoint.refresh_from_db()
        self.assertEqual(self.endpoint.session_limit, 1)
        values["session_limit"] = 2
        self.assertTrue(AcpEndpointForm(values, instance=self.endpoint).is_valid())


class AcpCapacityTransactionTests(TransactionTestCase):
    def setUp(self):
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)

    def test_two_sessions_run_concurrently_on_one_endpoint(self):
        barrier = Barrier(2)

        class Handler(socketserver.StreamRequestHandler):
            def send(self, payload):
                self.wfile.write((json.dumps(payload) + "\n").encode())
                self.wfile.flush()

            def handle(self):
                request = json.loads(self.rfile.readline())
                self.send({"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": 1}})
                request = json.loads(self.rfile.readline())
                session_id = str(get_ident())
                self.send({"jsonrpc": "2.0", "id": request["id"], "result": {"sessionId": session_id}})
                request = json.loads(self.rfile.readline())
                barrier.wait(timeout=10)
                self.send({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {"sessionId": session_id, "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"},
                    }},
                })
                self.send({"jsonrpc": "2.0", "id": request["id"], "result": {"stopReason": "end_turn"}})

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        with Server(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = AcpEndpoint.objects.create(name="Primary", worker_id=f"test-{server.server_address[1]}", session_limit=2)
                register_test_presence(endpoint)
                tasks = [Task.objects.create(title=str(index), request="r", stage=Task.Stage.DEVELOPER) for index in range(2)]
                runs = [
                    create_run(task, stage=task.stage, task_version=0, request_snapshot="r", plan_snapshot="p")
                    for task in tasks
                ]
                runs = [claim_next_run(), claim_next_run()]

                def execute(run):
                    try:
                        asyncio.run(run_agent(run.pk, run.initial_prompt, endpoint.pk, run.stage))
                    finally:
                        close_old_connections()

                with patch("tasks.agent.open_worker", new=open_test_worker), ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(execute, runs))
                for run in runs:
                    run.refresh_from_db()
                    self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
                self.assertEqual(len({run.session_id for run in runs}), 2)
            finally:
                server.shutdown()
                thread.join(timeout=10)

    def test_concurrent_claims_do_not_exceed_capacity(self):
        endpoint = AcpEndpoint.objects.create(name="Primary", worker_id="test-12345", session_limit=1)
        register_test_presence(endpoint)
        tasks = [Task.objects.create(title=str(index), request="r", stage=Task.Stage.DEVELOPER) for index in range(2)]
        for task in tasks:
            create_run(task, stage=task.stage, task_version=0, request_snapshot="r", plan_snapshot="p")
        barrier = Barrier(2)

        def claim(task):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    run = claim_next_run()
                    return run.pk if run else None
                except OperationalError:
                    return None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, tasks))
        self.assertLessEqual(sum(result is not None for result in results), 1)
        self.assertLessEqual(AgentRun.objects.filter(acp_endpoint=endpoint, status=AgentRun.Status.RUNNING).count(), 1)
        if not any(results):
            run = claim_next_run()
            self.assertEqual(run.acp_endpoint_id, endpoint.pk)
