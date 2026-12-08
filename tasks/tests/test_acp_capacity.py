import asyncio
import json
import socketserver
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread, get_ident
from unittest.mock import patch

from django.db import IntegrityError, OperationalError, close_old_connections, transaction
from django.test import TestCase, TransactionTestCase

from ..acp import AcpUnavailable, create_run, endpoint_status, task_acp_state
from ..agent import run_agent
from ..agent_scheduler import claim_next_run
from ..forms import AcpEndpointForm
from ..models import AcpEndpoint, AgentRun, Task
from .fake_worker import open_test_worker


class AcpCapacityTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Primary", worker_id="test-12345")

    def task(self, endpoint=None):
        values = {}
        if endpoint:
            values = {"acp_selection": Task.AcpSelection.EXPLICIT, "selected_acp_endpoint": endpoint}
        return Task.objects.create(title="Task", request="Request", stage=Task.Stage.DEVELOPER, **values)

    def start(self, task):
        return create_run(task, stage=task.stage, task_version=task.version, request_snapshot="r", plan_snapshot="p")

    def test_default_capacity_and_automatic_fallback(self):
        self.assertEqual(self.endpoint.session_limit, 1)
        backup = AcpEndpoint.objects.create(name="Backup", worker_id="test-12346", priority=2, session_limit=1)
        runs = [self.start(self.task()) for _ in range(3)]
        self.assertTrue(all(run.acp_endpoint_id is None for run in runs))
        claimed = [claim_next_run() for _ in range(2)]
        self.assertEqual(claimed[0].acp_endpoint, self.endpoint)
        self.assertEqual(claimed[1].acp_endpoint, backup)
        self.assertIsNone(claim_next_run())
        self.assertFalse(task_acp_state(self.task())["busy"])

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
        self.assertFalse(task_acp_state(waiting_task)["busy"])
        self.assertEqual(endpoint_status(self.endpoint, 2), "Busy")
        waiting = self.start(waiting_task)
        self.assertIsNone(claim_next_run())
        first.status = AgentRun.Status.COMPLETED
        first.save(update_fields=["status"])
        self.assertFalse(task_acp_state(waiting_task)["busy"])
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
        self.assertFalse(AcpEndpointForm(values, instance=self.endpoint).is_valid())


class AcpCapacityTransactionTests(TransactionTestCase):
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
