import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
from django.test import SimpleTestCase
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from flamethrower.api_routes import RESOURCES
from flamethrower.skill_installer import SKILLS, install

TOKEN = "test-token-with-at-least-thirty-two-characters"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def handle_request(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length)) if length else None
        self.server.calls.append((self.command, self.path, payload, self.headers.get("Authorization")))
        if self.path == "/api/health/":
            challenge = payload["challenge"]
            project = os.path.normcase(str(self.server.project.resolve()))
            proof = hmac.new(
                TOKEN.encode(), f"{os.getpid()}:{challenge}:{project}".encode("utf-8"), hashlib.sha256,
            ).hexdigest()
            result = {"pid": os.getpid(), "project_proof": proof}
            status = 200
        elif self.path in ("/api/tasks/1/attachments/2/", "/api/large/") and self.headers.get("Authorization") == f"Bearer {TOKEN}":
            result = {"content_type": "image/png", "image_data": "A" * ((5 * 1024 * 1024 + 2) // 3 * 4)}
            status = 200
        elif self.headers.get("Authorization") == f"Bearer {TOKEN}" and self.path == "/api/error/":
            result = {"error": "Invalid request."}
            status = 400
        elif self.headers.get("Authorization") == f"Bearer {TOKEN}":
            result = {"method": self.command, "path": self.path, "payload": payload}
            status = 200
        else:
            result = {"error": "Unauthorized."}
            status = 401
        body = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = handle_request
    do_POST = handle_request
    do_PATCH = handle_request
    do_DELETE = handle_request


class ApiSkillsTests(SimpleTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        self.skills = install(self.project)
        self.script = self.skills / "flamethrower-api" / "scripts" / "flamethrower_api.py"

    def serve(self, project):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.project = project
        server.calls = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def record(self, project, server):
        storage = project / ".flamethrower"
        storage.mkdir(exist_ok=True)
        (storage / "server.json").write_text(json.dumps({
            "application": "flamethrower", "pid": os.getpid(), "port": server.server_port, "token": TOKEN,
        }), encoding="utf-8")

    def run_helper(self, project, method, endpoint, payload=None):
        return subprocess.run(
            [sys.executable, str(self.script), "--project", str(project), method, endpoint],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b"",
            capture_output=True, timeout=20, check=False,
        )

    def test_installs_all_skills_without_overwriting_and_documents_api_operations(self):
        self.assertEqual({path.name for path in self.skills.iterdir()}, set(SKILLS))
        docs = "\n".join((self.skills / name / "SKILL.md").read_text() for name in SKILLS)
        for _, route, _ in RESOURCES:
            self.assertIn(f"/api/{route}", docs)
        with self.assertRaisesMessage(ValueError, "not overwritten"):
            install(self.project)
        self.assertTrue(self.script.exists())

    def test_real_curl_round_trip_for_each_endpoint(self):
        server = self.serve(self.project)
        self.record(self.project, server)
        requests = [
            ("POST", "/api/tasks/", {"title": 'a "quoted" \\ é', "request": "line\nnext"}),
            ("GET", "/api/tasks/search/?query=search", None),
            ("PATCH", "/api/tasks/1/", {"version": 0, "stage_version": 0, "title": "Changed"}),
            ("DELETE", "/api/tasks/1/links/2/", None),
        ]
        for method, path, payload in requests:
            with self.subTest(method=method):
                result = self.run_helper(self.project, method, path, payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"method": method, "path": path, "payload": payload})
                self.assertNotIn(TOKEN.encode(), result.stdout + result.stderr)
                self.assertEqual(server.calls[-1], (method, path, payload, f"Bearer {TOKEN}"))

    def test_attachment_read_accepts_an_image_sized_response_only_on_its_route(self):
        server = self.serve(self.project)
        self.record(self.project, server)

        result = self.run_helper(self.project, "GET", "/api/tasks/1/attachments/2/")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(result.stdout)["image_data"]), (5 * 1024 * 1024 + 2) // 3 * 4)

        result = self.run_helper(self.project, "GET", "/api/large/")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"oversized response", result.stderr)

    def test_copied_runtime_record_cannot_target_another_project(self):
        other = self.root / "other"
        other.mkdir()
        server = self.serve(self.project)
        self.record(other, server)
        result = self.run_helper(other, "GET", "/api/tasks/")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"does not match this project", result.stderr)
        self.assertEqual([call[1] for call in server.calls], ["/api/health/"])
        self.assertIsNone(server.calls[0][3])
        self.assertNotIn(TOKEN.encode(), result.stdout + result.stderr)

    def test_two_running_projects_use_their_own_server(self):
        other = self.root / "other"
        other.mkdir()
        first = self.serve(self.project)
        second = self.serve(other)
        self.record(self.project, first)
        self.record(other, second)
        for project, query in ((self.project, "first"), (other, "second")):
            result = self.run_helper(project, "GET", f"/api/tasks/search/?query={query}")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(first.calls[-1][1], "/api/tasks/search/?query=first")
        self.assertEqual(second.calls[-1][1], "/api/tasks/search/?query=second")

    def test_api_error_is_reported_as_failure(self):
        server = self.serve(self.project)
        self.record(self.project, server)
        result = self.run_helper(self.project, "GET", "/api/error/")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"HTTP 400: Invalid request.", result.stderr)
        self.assertNotIn(TOKEN.encode(), result.stdout + result.stderr)

    def test_missing_runtime_record_fails_without_fallback(self):
        result = self.run_helper(self.project, "GET", "/api/tasks/")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"No runtime record", result.stderr)

    def test_refuses_urls_outside_api_before_contacting_server(self):
        server = self.serve(self.project)
        self.record(self.project, server)
        for endpoint in ("/api/%2e%2e/admin/", "/api/../admin/", "http://example.test/api/"):
            result = self.run_helper(self.project, "GET", endpoint)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(server.calls, [])
