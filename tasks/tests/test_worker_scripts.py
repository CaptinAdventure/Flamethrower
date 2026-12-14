import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless


class WorkerScriptTests(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory(prefix="flamethrower worker scripts "))
        self.root = Path(self.directory)
        self.project = self.root / "project with spaces"
        storage = self.project / ".flamethrower"
        storage.mkdir(parents=True)
        (storage / ".amqpconnection").write_text("amqp://unused.invalid/test", encoding="utf-8")
        self.source = Path(__file__).resolve().parents[2]

    def prepare_script(self, name, python_path):
        script = self.root / name
        shutil.copyfile(self.source / name, script)
        python = self.root / ".venv" / python_path
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "-c" ]; then exit 0; fi\n'
            'if [ "$1" = "-m" ] && [ "$2" = "flamethrower.local_rabbit" ]; then\n'
            '  printf "%s\\n" "$4" >> "$FLAMETHROWER_TEST_RABBIT_LOG"\n'
            '  exit "${FLAMETHROWER_TEST_RABBIT_EXIT:-0}"\n'
            'fi\n'
            'printf "%s\\n" "$@"\n',
            encoding="utf-8",
        )
        python.chmod(0o700)
        return script

    def check_ui_script(self, name, python_path, launcher_name, command):
        script = self.prepare_script(name, python_path)
        launcher = self.root / ".venv" / Path(python_path).parent / launcher_name
        launcher.write_text(
            '#!/bin/sh\n'
            'case "$*" in\n'
            '  *--migrate-only*) printf "migrate\\n" >> "$FLAMETHROWER_TEST_LAUNCH_LOG"; '
            'exit "$FLAMETHROWER_TEST_MIGRATION_EXIT" ;;\n'
            '  *) for argument; do\n'
            '       if [ "$argument" = "--lan" ]; then\n'
            '         printf "launcher\\n" >> "$FLAMETHROWER_TEST_LAUNCH_LOG"; exit 0\n'
            '       fi\n'
            '     done\n'
            '     printf "Launcher missing --lan\\n" >&2; exit 18 ;;\n'
            'esac\n',
            encoding="utf-8",
        )
        launcher.chmod(0o700)
        log = self.root / "startup.log"
        for migration_exit in ("0", "17"):
            with self.subTest(migration_exit=migration_exit):
                log.write_text("", encoding="utf-8")
                result = subprocess.run(
                    [*command, str(script), str(self.project)],
                    env={
                        **os.environ, "COMPUTERNAME": "test-host",
                        "FLAMETHROWER_TEST_LAUNCH_LOG": str(log),
                        "FLAMETHROWER_TEST_MIGRATION_EXIT": migration_exit,
                    },
                    capture_output=True, text=True, timeout=15,
                )
                if migration_exit == "0":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(log.read_text().splitlines(), ["migrate", "launcher"])
                    self.assertIn("Starting worker", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(log.read_text().splitlines(), ["migrate"])
                    self.assertNotIn("Starting worker", result.stdout)

    @skipUnless(os.name != "nt" and shutil.which("bash"), "Requires POSIX Bash")
    def test_bash_ui_script_migrates_before_starting_and_stops_on_failure(self):
        self.check_ui_script("run-flamethrower-ui.sh", "bin/python", "flamethrower", ["bash"])

    @skipUnless(os.name != "nt" and shutil.which("pwsh"), "Requires PowerShell on POSIX for the test executable")
    def test_powershell_ui_script_migrates_before_starting_and_stops_on_failure(self):
        self.check_ui_script(
            "Run-FlamethrowerUI.ps1", "Scripts/python.exe", "flamethrower.exe",
            ["pwsh", "-NoLogo", "-NoProfile", "-File"],
        )

    @skipUnless(os.name != "nt" and shutil.which("bash"), "Requires POSIX Bash")
    def test_bash_worker_script_passes_junie_and_defaults_to_copilot(self):
        script = self.prepare_script("run-worker.sh", "bin/python")
        for arguments, agent in (([], "copilot"), (["junie"], "junie")):
            with self.subTest(agent=agent):
                result = subprocess.run(
                    ["bash", str(script), str(self.project), "test-worker", *arguments],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"--project\n{self.project}\n--agent\n{agent}\n", result.stdout)
        invalid = subprocess.run(
            ["bash", str(script), str(self.project), "test-worker", "unknown"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("Unsupported agent", invalid.stderr)

    @skipUnless(os.name != "nt" and shutil.which("pwsh"), "Requires PowerShell on POSIX for the test executable")
    def test_powershell_worker_script_passes_junie_and_defaults_to_copilot(self):
        script = self.prepare_script("Run-Worker.ps1", "Scripts/python.exe")
        for arguments, agent in (([], "copilot"), (["-Agent", "Junie"], "junie")):
            with self.subTest(agent=agent):
                result = subprocess.run(
                    ["pwsh", "-NoLogo", "-NoProfile", "-File", str(script),
                     str(self.project), "test-worker", *arguments],
                    env={**os.environ, "COMPUTERNAME": "test-host"},
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"--project\n{self.project}\n--agent\n{agent}\n", result.stdout)
        named = subprocess.run(
            ["pwsh", "-NoLogo", "-NoProfile", "-File", str(script),
             "-Project", str(self.project), "-WorkerId", "named-worker", "-Agent", "junie"],
            env={**os.environ, "COMPUTERNAME": "test-host"},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(named.returncode, 0, named.stderr)
        self.assertIn(f"--worker-id\nnamed-worker\n--project\n{self.project}\n--agent\njunie\n", named.stdout)

    def check_rabbit_flag(self, script_name, python_path, command, flags):
        script = self.prepare_script(script_name, python_path)
        launcher_name = "flamethrower.exe" if script_name.endswith(".ps1") else "flamethrower"
        launcher = self.root / ".venv" / Path(python_path).parent / launcher_name
        launcher.write_text('#!/bin/sh\nexit 0\n', encoding="utf-8")
        launcher.chmod(0o700)
        log = self.root / "rabbit.log"
        for flag in flags:
            for position in ("before", "after"):
                with self.subTest(script=script_name, flag=flag, position=position):
                    log.write_text("")
                    arguments = [flag, str(self.project)] if position == "before" else [str(self.project), flag]
                    result = subprocess.run(
                        [*command, str(script), *arguments],
                        env={**os.environ, "COMPUTERNAME": "test-host", "FLAMETHROWER_TEST_RABBIT_LOG": str(log)},
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(log.read_text().splitlines(), [str(self.project)])
        result = subprocess.run(
            [*command, str(script), str(self.project), flags[0]],
            env={
                **os.environ, "COMPUTERNAME": "test-host", "FLAMETHROWER_TEST_RABBIT_LOG": str(log),
                "FLAMETHROWER_TEST_RABBIT_EXIT": "1",
            },
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Starting worker", result.stdout)

    @skipUnless(os.name != "nt" and shutil.which("bash"), "Requires POSIX Bash")
    def test_bash_ui_accepts_rabbit_flag_and_aborts_on_failure(self):
        self.check_rabbit_flag("run-flamethrower-ui.sh", "bin/python", ["bash"], ["--rabbit"])

    @skipUnless(os.name != "nt" and shutil.which("pwsh"), "Requires PowerShell on POSIX for the test executable")
    def test_powershell_ui_accepts_rabbit_flag_and_aborts_on_failure(self):
        self.check_rabbit_flag(
            "Run-FlamethrowerUI.ps1", "Scripts/python.exe", ["pwsh", "-NoLogo", "-NoProfile", "-File"],
            ["--rabbit", "-Rabbit"],
        )

    @skipUnless(os.name != "nt" and shutil.which("bash"), "Requires POSIX Bash")
    def test_bash_worker_rejects_rabbit_flag(self):
        script = self.prepare_script("run-worker.sh", "bin/python")
        for arguments in (["--rabbit", str(self.project)], [str(self.project), "--rabbit"]):
            with self.subTest(arguments=arguments):
                result = subprocess.run(["bash", str(script), *arguments], capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("only in the UI startup script", result.stderr)

    @skipUnless(os.name != "nt" and shutil.which("pwsh"), "Requires PowerShell on POSIX for the test executable")
    def test_powershell_worker_rejects_rabbit_flag(self):
        script = self.prepare_script("Run-Worker.ps1", "Scripts/python.exe")
        for flag in ("--rabbit", "-Rabbit"):
            for arguments in ([flag, str(self.project)], [str(self.project), flag]):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        ["pwsh", "-NoLogo", "-NoProfile", "-File", str(script), *arguments],
                        env={**os.environ, "COMPUTERNAME": "test-host"},
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("only in the UI startup script", result.stderr)
