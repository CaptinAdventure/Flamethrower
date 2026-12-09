import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase as UnitTestCase, skipUnless
from unittest.mock import patch

import aio_pika
from acp.interfaces import Client
from asgiref.sync import async_to_sync, sync_to_async
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.urls import reverse

from flamethrower.rabbit_transport import connect_worker, open_worker, worker_queue
from flamethrower.rabbit_worker import RabbitWorker, run_worker
from ..forms import AcpEndpointForm
from ..models import AcpEndpoint, AgentRun, RepositorySettings, Task
from ..rabbit_gateway import conversation_request


class WorkerOnlyMigrationTests(UnitTestCase):
    def test_upgrade_retires_direct_endpoints_without_rewriting_run_history(self):
        alias = "worker_migration"
        with TemporaryDirectory() as directory:
            connections.databases[alias] = {
                **connection.settings_dict, "NAME": str(Path(directory) / "migration.sqlite3"),
            }
            database = connections[alias]
            try:
                before = [("tasks", "0009_rabbitmq_endpoints")]
                executor = MigrationExecutor(database)
                executor.migrate(before)
                old = executor.loader.project_state(before).apps
                endpoints = old.get_model("tasks", "AcpEndpoint").objects.using(alias)
                runs = old.get_model("tasks", "AgentRun").objects.using(alias)
                direct = endpoints.create(name="Old", host="127.0.0.1", port=4312, session_limit=5)
                worker = endpoints.create(
                    name="Mac", transport="rabbitmq", worker_id=f"retired-endpoint-{direct.pk}", port=1,
                    session_limit=1,
                )
                run = runs.create(
                    stage="project", task_version=0, acp_endpoint=direct, request_snapshot="Original request",
                    plan_snapshot="", status="completed", session_id="original-session",
                )
                recorded = runs.create(
                    stage="project", task_version=0, acp_endpoint=direct, request_snapshot="Older request",
                    plan_snapshot="", status="completed", acp_host="localhost", acp_port=3000,
                )
                after = [("tasks", "0010_worker_only")]
                executor = MigrationExecutor(database)
                executor.migrate(after)
                current = executor.loader.project_state(after).apps
                retired = current.get_model("tasks", "AcpEndpoint").objects.using(alias).get(pk=direct.pk)
                self.assertFalse(retired.enabled)
                self.assertIn("127.0.0.1:4312", retired.last_error)
                self.assertNotEqual(retired.worker_id, worker.worker_id)
                self.assertEqual(retired.session_limit, 1)
                current_worker = current.get_model("tasks", "AcpEndpoint").objects.using(alias).get(pk=worker.pk)
                self.assertEqual(current_worker.worker_id, worker.worker_id)
                self.assertTrue(current_worker.enabled)
                current_runs = current.get_model("tasks", "AgentRun").objects.using(alias)
                history = current_runs.get(pk=run.pk)
                self.assertEqual((history.acp_host, history.acp_port), ("127.0.0.1", 4312))
                self.assertEqual((history.request_snapshot, history.status, history.session_id),
                                 ("Original request", "completed", "original-session"))
                history = current_runs.get(pk=recorded.pk)
                self.assertEqual((history.acp_host, history.acp_port), ("localhost", 3000))
            finally:
                database.close()
                del connections[alias]
                del connections.databases[alias]


class RabbitEndpointTests(TestCase):
    def test_worker_form_accepts_no_tcp_address_and_rejects_duplicate_or_invalid_workers(self):
        data = {
            "name": "Mac", "worker_id": "demo.mac",
            "session_limit": 1, "priority": 1, "enabled": "on",
        }
        form = AcpEndpointForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        endpoint = form.save()
        self.assertEqual(endpoint.address, "RabbitMQ worker demo.mac")
        for changes, field in (
            ({"name": "Duplicate"}, "worker_id"),
            ({"worker_id": "bad/id"}, "worker_id"),
            ({"worker_id": "other", "session_limit": 2}, "session_limit"),
        ):
            with self.subTest(changes=changes):
                invalid = AcpEndpointForm({**data, **changes})
                self.assertFalse(invalid.is_valid())
                self.assertIn(field, invalid.errors)

    def test_broker_run_never_auto_approves_host_filesystem_permissions(self):
        from asgiref.sync import async_to_sync
        from ..agent import auto_approve_safe_operation

        endpoint = AcpEndpoint.objects.create(name="Mac", worker_id="mac", session_limit=1)
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        RepositorySettings.objects.filter(pk=1).update(allowed_command_prefixes=["python"])
        result = async_to_sync(auto_approve_safe_operation)(
            run.pk, {"kind": "execute", "rawInput": {"command": "python example.py"}},
            [], {"optionId": "allow", "kind": "allow_once"},
        )
        self.assertIsNone(result)
        self.assertFalse(run.permissions.exists())

    def test_worker_uses_removable_flamethrower_rule_but_not_other_mcp_rules(self):
        from asgiref.sync import async_to_sync
        from ..agent import auto_approve_safe_operation
        endpoint = AcpEndpoint.objects.create(name="Mac", worker_id="mac", session_limit=1)
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        rule = {"server": "flamethrower", "tool": None}
        RepositorySettings.objects.filter(pk=1).update(allowed_mcp_tools=[rule, {"server": "Other", "tool": None}])
        approve = async_to_sync(auto_approve_safe_operation)
        option = {"optionId": "allow", "kind": "allow_once"}

        def call(server, tool, origin_kind="other"):
            return {
                "kind": "other", "title": tool, "rawInput": {"x": 1},
                "originToolCall": {"kind": origin_kind, "title": f"{server}-{tool}", "rawInput": {"x": 1}},
            }

        for tool in ("get_task", "update_task"):
            self.assertEqual(approve(run.pk, call("flamethrower", tool), [option], option), "allow")
        decision = json.loads(run.events.filter(kind="permission decision").first().content)
        self.assertEqual(decision["origin"], "repository_mcp_policy")
        self.assertEqual(decision["allowedMcpRule"], rule)
        self.assertIsNone(approve(run.pk, call("Other", "get_task"), [option], option))
        self.assertIsNone(approve(run.pk, call("flamethrower-other", "get_task"), [option], option))
        self.assertIsNone(approve(run.pk, call("flamethrower", "get_task", "read"), [option], option))
        invalid = call("flamethrower", "get_task")
        invalid["rawInput"] = {"x": 2}
        self.assertIsNone(approve(run.pk, invalid, [option], option))
        self.assertEqual(self.client.post(reverse("remove_mcp_rule"), {
            "scope": "server", "server": "flamethrower",
        }).status_code, 302)
        self.assertIsNone(approve(run.pk, call("flamethrower", "get_task"), [option], option))

    def test_worker_identity_cannot_change_while_a_run_is_reserved(self):
        endpoint = AcpEndpoint.objects.create(
            name="Mac", worker_id="mac", session_limit=1,
        )
        task = Task.objects.create(title="Demo", request="Demo")
        AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.INTERRUPTED,
            request_snapshot="Demo", plan_snapshot="Plan",
        )
        form = AcpEndpointForm({
            "name": "Mac", "worker_id": "different",
            "session_limit": 1, "priority": 1, "enabled": "on",
        }, instance=endpoint)
        self.assertFalse(form.is_valid())
        self.assertIn("Resolve active", str(form.non_field_errors()))

    def test_interrupted_worker_is_not_automatically_resumed(self):
        from ..agent_scheduler import claim_next_run, recover_interrupted_runs

        endpoint = AcpEndpoint.objects.create(
            name="Mac", worker_id="mac", session_limit=1,
        )
        task = Task.objects.create(title="Demo", request="Demo")
        run = AgentRun.objects.create(
            task=task, acp_endpoint=endpoint, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="Demo", plan_snapshot="Plan", session_id="old-session",
        )
        recover_interrupted_runs()
        self.assertIsNone(claim_next_run())
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.INTERRUPTED)
        self.assertEqual(run.session_id, "old-session")


class RabbitConversationTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Demo", request="Demo", stage=Task.Stage.DEVELOPER,
            state=Task.State.PLAN_APPROVED,
        )
        self.run = AgentRun.objects.create(
            task=self.task, task_version=0, stage=self.task.stage,
            status=AgentRun.Status.RUNNING, request_snapshot="Demo", plan_snapshot="Plan",
        )

    def call(self, method, suffix, payload=None):
        return conversation_request(self.run.pk, {
            "method": method, "endpoint": f"/api/tasks/{self.task.pk}/{suffix}", "payload": payload,
        })

    def test_worker_can_join_post_read_and_reply_on_its_task(self):
        status, first = self.call("POST", "participants/", {})
        self.assertEqual(status, 200)
        status, comment = self.call("POST", "comments/", {
            "nickname": first["nickname"], "subject": "Handoff", "body": "API contract is ready.",
        })
        self.assertEqual(status, 201)
        _, second = self.call("POST", "participants/", {})
        status, read = self.call("POST", "comments/read/", {"nickname": second["nickname"]})
        self.assertEqual(status, 200)
        self.assertEqual(read["results"][0]["id"], comment["id"])
        status, reply = self.call("POST", "comments/", {
            "nickname": second["nickname"], "subject": "Received", "body": "Building the client.",
            "reply_to": comment["id"],
        })
        self.assertEqual(status, 201)
        self.assertEqual(reply["reply_to"], comment["id"])

    def test_gateway_rejects_other_tasks_mutations_and_inactive_runs(self):
        for endpoint in (
            f"/api/tasks/{self.task.pk + 1}/comments/",
            f"/api/tasks/{self.task.pk}/request-approval/",
            "http://example.test/api/tasks/1/comments/",
        ):
            with self.subTest(endpoint=endpoint):
                status, _ = conversation_request(self.run.pk, {
                    "method": "POST", "endpoint": endpoint, "payload": {},
                })
                self.assertEqual(status, 403)
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["status"])
        self.assertEqual(self.call("POST", "participants/", {})[0], 403)


FAKE_ACP = r"""
import json, sys
for line in sys.stdin:
    value = json.loads(line)
    if value.get("method") == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []}
    elif value.get("method") == "session/new":
        result = {"sessionId": value["params"]["cwd"]}
    else:
        result = value.get("params", {})
    print(json.dumps({"jsonrpc": "2.0", "id": value["id"], "result": result}), flush=True)
"""


@skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "Set test broker URL for live RabbitMQ checks.")
class LiveRabbitTransportTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"],
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.worker = RabbitWorker(
            f"test-{uuid.uuid4().hex}", self.directory.name, [sys.executable, "-u", "-c", FAKE_ACP],
        )
        self.connection = await aio_pika.connect(os.environ["FLAMETHROWER_RABBITMQ_URL"])
        self.channel = await self.connection.channel(publisher_confirms=True, on_return_raises=True)
        queue = await self.channel.declare_queue(
            worker_queue(self.worker.worker_id), exclusive=True, auto_delete=True,
        )
        self.worker.exchange = self.channel.default_exchange

        async def consume(message):
            async with message.process(requeue=False):
                await self.worker.handle_message(message)

        await queue.consume(consume)

    async def asyncTearDown(self):
        for channel_id in list(self.worker.channels):
            await self.worker._close(channel_id, notify=False)
        await self.connection.close()

    async def test_real_acp_session_uses_worker_checkout_and_closes_child(self):
        reader, writer = await open_worker(self.worker.worker_id, task_id=5)

        class Probe(Client):
            async def session_update(self, session_id, update, **kwargs):
                return None

        connection = connect_worker(Probe(), reader, writer)
        try:
            initialized = await asyncio.wait_for(connection.initialize(protocol_version=1), 10)
            self.assertEqual(initialized.protocol_version, 1)
            session = await asyncio.wait_for(connection.new_session(cwd="WRONG-HOST-PATH", mcp_servers=[]), 10)
            self.assertEqual(session.session_id, str(Path(self.directory.name).resolve()))
            child = self.worker.channels[writer.channel_id].process
        finally:
            await connection.close()
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(child.wait(), 10)
        self.assertIsNotNone(child.returncode)

    async def test_installed_helper_routes_comments_without_host_runtime_credentials(self):
        requests = []

        async def api_handler(message):
            requests.append(message)
            return 201, {"id": 42, "body": message["payload"]["body"]}

        _, writer = await open_worker(self.worker.worker_id, task_id=5, api_handler=api_handler)
        try:
            worker_channel = self.worker.channels[writer.channel_id]
            env = os.environ.copy()
            env["FLAMETHROWER_API_CONNECTION"] = worker_channel.connection_file
            script = Path(__file__).resolve().parents[2] / "flamethrower" / "skill_bundle" / "flamethrower-api" / "scripts" / "flamethrower_api.py"
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(script), "--project", self.directory.name,
                "POST", "/api/tasks/5/comments/",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps({
                "nickname": "Agent", "subject": "Handoff", "body": "Contract ready",
            }).encode()), 20)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), {"id": 42, "body": "Contract ready"})
            self.assertEqual(requests[0]["endpoint"], "/api/tasks/5/comments/")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_worker_loss_interrupts_stream_without_start_replay(self):
        reader, writer = await open_worker(self.worker.worker_id, task_id=5)
        try:
            await self.worker._close(writer.channel_id, notify=True)
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(reader.readline(), 10)
            self.assertEqual(len(self.worker.seen_channel_ids), 1)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_malformed_acp_frame_interrupts_and_cleans_up_worker(self):
        reader, writer = await open_worker(self.worker.worker_id, task_id=5)
        try:
            with self.assertLogs("flamethrower.rabbit_transport", level="ERROR"):
                with self.assertRaises(ConnectionError):
                    writer.write(b"not JSON\n")
                    await writer.drain()
                    await asyncio.wait_for(reader.readline(), 10)
            self.assertEqual(len(self.worker.seen_channel_ids), 1)
        finally:
            writer.close()
            await writer.wait_closed()
        self.assertNotIn(writer.channel_id, self.worker.channels)

    async def test_worker_exits_when_broker_connection_closes(self):
        connected = asyncio.get_running_loop().create_future()
        ready = asyncio.Event()
        real_connect = aio_pika.connect

        async def connect(*args, **kwargs):
            connection = await real_connect(*args, **kwargs)
            connected.set_result(connection)
            return connection

        def capture_ready(*args, **kwargs):
            if args and " ready in " in str(args[0]):
                ready.set()

        with patch("aio_pika.connect", side_effect=connect), patch("builtins.print", side_effect=capture_ready):
            worker = asyncio.create_task(run_worker(
                f"disconnect-{uuid.uuid4().hex}", self.directory.name, [sys.executable, "-u", "-c", FAKE_ACP],
            ))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                await connected.result().close()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(worker, 10)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)


COMMENTING_ACP = r"""
import json, re, subprocess, sys
def send(value):
    print(json.dumps(value), flush=True)
def api(method, endpoint, payload):
    result = subprocess.run(
        [sys.executable, "-m", "flamethrower.api_client", "--project", ".", method, endpoint],
        input=json.dumps(payload).encode(), capture_output=True, timeout=20,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return json.loads(result.stdout)
for line in sys.stdin:
    value = json.loads(line)
    method = value.get("method")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": []}
    elif method == "session/new":
        result = {"sessionId": "demo-session"}
    elif method == "session/prompt":
        text = value["params"]["prompt"][0]["text"]
        task = re.search(r"Task #(\d+) has a shared", text)[1]
        base = "/api/tasks/" + task + "/"
        nickname = api("POST", base+"participants/", {})["nickname"]
        comments = api("POST", base+"comments/read/", {"nickname": nickname})["results"]
        body = {"nickname": nickname, "subject": "Handoff", "body": sys.argv[1]}
        if comments:
            body["reply_to"] = comments[-1]["id"]
        api("POST", base+"comments/", body)
        send({"jsonrpc":"2.0", "method":"session/update", "params":{
            "sessionId":"demo-session", "update":{"sessionUpdate":"agent_message_chunk",
            "content":{"type":"text","text":"FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"}}
        }})
        result = {"stopReason": "end_turn"}
    else:
        continue
    send({"jsonrpc":"2.0", "id":value["id"], "result":result})
"""


@skipUnless(os.environ.get("FLAMETHROWER_TEST_RABBITMQ_URL"), "Set test broker URL for live RabbitMQ checks.")
class RabbitRunIntegrationTests(TestCase):
    def test_two_workers_handoff_through_real_task_comments(self):
        from ..acp import create_run
        from ..agent import run_agent
        from ..agent_scheduler import claim_next_run

        endpoints = [
            AcpEndpoint.objects.create(
                name=name, worker_id=f"test-{uuid.uuid4().hex}", session_limit=1,
            ) for name in ("Windows", "Mac")
        ]
        task = Task.objects.create(
            title="Demo", request="Coordinate through comments.", plan="Use project-relative paths.",
            stage=Task.Stage.DEVELOPER, state=Task.State.PLAN_APPROVED,
        )

        def prepare(endpoint):
            task.acp_selection = Task.AcpSelection.EXPLICIT
            task.selected_acp_endpoint = endpoint
            task.save(update_fields=["acp_selection", "selected_acp_endpoint"])
            create_run(
                task, stage=task.stage, task_version=task.version, work_cycle=task.work_cycle,
                request_snapshot=task.request, plan_snapshot=task.plan,
            )
            return claim_next_run()

        async def scenario(root):
            connection = await aio_pika.connect(os.environ["FLAMETHROWER_RABBITMQ_URL"])
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            workers = []
            try:
                for endpoint in endpoints:
                    project = root / endpoint.name
                    project.mkdir()
                    worker = RabbitWorker(
                        endpoint.worker_id, project,
                        [sys.executable, "-u", "-c", COMMENTING_ACP, endpoint.name],
                    )
                    worker.exchange = channel.default_exchange
                    workers.append(worker)
                    queue = await channel.declare_queue(
                        worker_queue(endpoint.worker_id), exclusive=True, auto_delete=True,
                    )

                    async def consume(message, selected=worker):
                        async with message.process(requeue=False):
                            await selected.handle_message(message)

                    await queue.consume(consume)
                    run = await sync_to_async(prepare)(endpoint)
                    await asyncio.wait_for(run_agent(
                        run.pk, run.initial_prompt, endpoint.pk, run.stage,
                    ), 40)
            finally:
                for worker in workers:
                    for channel_id in list(worker.channels):
                        await worker._close(channel_id, notify=False)
                await connection.close()

        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "FLAMETHROWER_RABBITMQ_URL": os.environ["FLAMETHROWER_TEST_RABBITMQ_URL"],
        }):
            async_to_sync(scenario)(Path(directory))
        runs = list(task.runs.order_by("id"))
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
        comments = list(task.comments.order_by("id"))
        self.assertEqual([comment.body for comment in comments], ["Windows", "Mac"])
        self.assertEqual(comments[1].reply_to_id, comments[0].pk)
        self.assertTrue(comments[0].receipts.exists())
