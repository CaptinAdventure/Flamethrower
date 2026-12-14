import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from flamethrower import local_rabbit


class LocalRabbitTests(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.project = Path(self.directory)
        self.storage = self.project / ".flamethrower"
        self.path = self.storage / ".amqpconnection"
        self.container = None
        self.commands = []
        self.docker = self.enterContext(patch.object(local_rabbit, "docker", side_effect=self.fake_docker))
        self.enterContext(patch.object(local_rabbit, "inspect", side_effect=lambda name: self.container))
        self.ready = self.enterContext(patch.object(local_rabbit, "wait_for_broker", new_callable=AsyncMock))

    def fake_docker(self, *args, environment=None):
        self.commands.append(args)
        if args[:2] == ("container", "ls"):
            return self.container["Name"] if self.container else ""
        if args[:2] == ("container", "run"):
            name = args[args.index("--name") + 1]
            project_id = args[args.index("--label") + 1].split("=", 1)[1]
            self.container = {
                "Name": name,
                "Config": {
                    "Labels": {local_rabbit.LABEL: project_id},
                    "Env": [f"{key}={environment[key]}" for key in ("RABBITMQ_DEFAULT_USER", "RABBITMQ_DEFAULT_PASS")],
                },
                "State": {"Running": True},
                "HostConfig": {"PortBindings": {"5672/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]}},
                "NetworkSettings": {"Ports": {"5672/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49152"}]}},
            }
        if args[:2] == ("container", "start"):
            self.container["State"]["Running"] = True
        return ""

    def test_creates_reuses_and_restarts_project_broker(self):
        name = local_rabbit.start(self.project)
        original = self.path.read_text()
        self.assertTrue(original.startswith("amqp://flamethrower:"))
        self.assertTrue(original.endswith("@127.0.0.1:49152/%2F"))
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(local_rabbit.start(self.project), name)
        self.assertEqual(self.path.read_text(), original)
        self.assertEqual(sum(cmd[:2] == ("container", "run") for cmd in self.commands), 1)
        self.container["State"]["Running"] = False
        self.container["NetworkSettings"]["Ports"]["5672/tcp"][0]["HostPort"] = "49153"
        self.assertEqual(local_rabbit.start(self.project), name)
        self.assertTrue(self.path.read_text().endswith("@127.0.0.1:49153/%2F"))
        self.assertEqual(self.ready.await_count, 3)

    def test_existing_unrelated_connection_is_not_overwritten(self):
        self.storage.mkdir()
        self.path.write_text("amqps://external.example/project")
        with self.assertRaisesRegex(RuntimeError, "connection file already exists"):
            local_rabbit.start(self.project)
        self.assertEqual(self.path.read_text(), "amqps://external.example/project")
        self.assertFalse(any(cmd[:2] == ("container", "run") for cmd in self.commands))

    def test_does_not_replace_changed_connection_or_start_unowned_container(self):
        local_rabbit.start(self.project)
        self.path.write_text("amqp://other:secret@127.0.0.1:1234/%2F")
        self.container["State"]["Running"] = False
        with self.assertRaisesRegex(RuntimeError, "not for this container"):
            local_rabbit.start(self.project)
        self.assertFalse(any(cmd[:2] == ("container", "start") for cmd in self.commands))
        self.assertEqual(self.path.read_text(), "amqp://other:secret@127.0.0.1:1234/%2F")
        self.container["Config"]["Labels"] = {}
        with self.assertRaisesRegex(RuntimeError, "not owned"):
            local_rabbit.start(self.project)

    def test_readiness_failure_does_not_write_connection(self):
        self.ready.side_effect = RuntimeError("Not ready")
        with self.assertRaisesRegex(RuntimeError, "Not ready"):
            local_rabbit.start(self.project)
        self.assertFalse(self.path.exists())

    def test_refuses_container_exposed_beyond_loopback(self):
        local_rabbit.start(self.project)
        original = self.path.read_text()
        self.container["NetworkSettings"]["Ports"]["5672/tcp"][0]["HostIp"] = "0.0.0.0"
        with self.assertRaisesRegex(RuntimeError, "exclusively to localhost"):
            local_rabbit.start(self.project)
        self.assertEqual(self.path.read_text(), original)

    def test_symlinked_connection_is_rejected(self):
        self.storage.mkdir()
        try:
            self.path.symlink_to(self.project / "other")
        except OSError:
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(RuntimeError, "symlinked"):
            local_rabbit.start(self.project)
        self.docker.assert_not_called()
