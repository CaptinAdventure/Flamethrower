import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from django.test import SimpleTestCase
from pathlib import Path
from unittest.mock import patch

from flamethrower.launcher import prepare_storage, runtime_record


class RuntimeRecordTests(SimpleTestCase):
    def test_migration_only_upgrades_the_project_database_without_starting_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            prepare_storage(project)
            environment = {
                **os.environ, "FLAMETHROWER_PROJECT": str(project),
                "DJANGO_SETTINGS_MODULE": "flamethrower.settings",
            }
            setup = subprocess.run(
                [sys.executable, "-c",
                 "import django; django.setup(); "
                 "from django.core.management import call_command; "
                 "call_command('migrate', 'tasks', '0030_task_model_selection', interactive=False, verbosity=0)"],
                env=environment, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(setup.returncode, 0, setup.stderr)
            database = project / ".flamethrower" / "tasks.sqlite3"
            with sqlite3.connect(database) as db:
                self.assertIn("finished", {row[1] for row in db.execute("PRAGMA table_info(tasks_task)")})
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    result = subprocess.run(
                        [sys.executable, "-c", "from flamethrower.launcher import main; main()",
                         str(project), "--migrate-only"],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("Open:", result.stdout)
                    self.assertFalse((project / ".flamethrower" / "server.json").exists())
            with sqlite3.connect(database) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(tasks_task)")}
                self.assertIn("approval_state", columns)
                self.assertNotIn("finished", columns)
                self.assertNotIn("acp_selection", columns)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM django_migrations WHERE app = 'tasks' AND name = '0031_task_consistency'",
                ).fetchone()[0], 1)

    def test_records_port_replaces_stale_file_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            prepare_storage(project)
            path = project / ".flamethrower" / "server.json"
            path.write_text(json.dumps({"application": "flamethrower", "pid": 123, "port": 1234}))
            with runtime_record(path.parent, 4321):
                self.assertEqual(json.loads(path.read_text()), {
                    "application": "flamethrower", "pid": os.getpid(), "port": 4321,
                })
            self.assertFalse(path.exists())

    def test_does_not_remove_a_replaced_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            storage = Path(temporary)
            path = storage / "server.json"
            replacement = {"application": "flamethrower", "pid": 123, "port": 1234}
            with runtime_record(storage, 4321):
                path.write_text(json.dumps(replacement))
            self.assertEqual(json.loads(path.read_text()), replacement)

    def test_invalid_or_symlinked_files_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            storage = Path(temporary)
            path = storage / "server.json"
            path.write_text("unrelated data")
            with self.assertRaises(ValueError):
                with runtime_record(storage, 4321):
                    self.fail("Invalid file was accepted")
            self.assertEqual(path.read_text(), "unrelated data")
            path.unlink()
            target = storage / "target"
            target.write_text("preserve")
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                with runtime_record(storage, 4321):
                    self.fail("Symlink was accepted")
            self.assertEqual(target.read_text(), "preserve")
            self.assertTrue(path.is_symlink())

    def test_exception_cleans_up_and_failed_write_leaves_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            storage = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "failure"):
                with runtime_record(storage, 4321):
                    raise RuntimeError("failure")
            self.assertFalse((storage / "server.json").exists())
            with patch("flamethrower.launcher.os.replace", side_effect=OSError("cannot write")):
                with self.assertRaises(OSError):
                    with runtime_record(storage, 4321):
                        self.fail("Write failure was ignored")
            self.assertEqual(list(storage.iterdir()), [])

    def test_launcher_publishes_actual_pid_and_port_and_cleans_up_on_signals(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            path = project / ".flamethrower" / "server.json"
            for signum, lan in ((signal.SIGINT, False), (signal.SIGTERM, True)):
                with self.subTest(signal=signum, lan=lan):
                    arguments = ["--lan"] if lan else []
                    process = subprocess.Popen(
                        [sys.executable, "-c", "from flamethrower.launcher import main; main()",
                         "--no-browser", *arguments, str(project)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    try:
                        deadline = time.monotonic() + 30
                        record = None
                        while time.monotonic() < deadline:
                            if process.poll() is not None:
                                self.fail(f"Launcher exited early: {process.communicate()}")
                            if path.exists():
                                record = json.loads(path.read_text())
                                try:
                                    with urllib.request.urlopen(f"http://127.0.0.1:{record['port']}/", timeout=1) as response:
                                        if response.status == 200:
                                            break
                                except (OSError, urllib.error.URLError):
                                    pass
                            time.sleep(0.1)
                        else:
                            self.fail("Launcher did not publish a responsive server.")
                        self.assertEqual(record["pid"], process.pid)
                        request = urllib.request.Request(
                            f"http://127.0.0.1:{record['port']}/",
                            headers={"Host": f"192.168.50.10:{record['port']}"},
                        )
                        if lan:
                            with urllib.request.urlopen(request, timeout=2) as response:
                                self.assertEqual(response.status, 200)
                        else:
                            with self.assertRaises(urllib.error.HTTPError) as error:
                                urllib.request.urlopen(request, timeout=2)
                            self.assertEqual(error.exception.code, 400)
                        process.send_signal(signum)
                        process.wait(timeout=15)
                        self.assertFalse(path.exists())
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)
                        process.communicate()
