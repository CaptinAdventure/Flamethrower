import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.http import FileResponse, JsonResponse
from django.test import override_settings
from django.urls import path

from flamethrower.urls import urlpatterns as app_urlpatterns
from ..models import AcpEndpoint, AgentQuestion, AgentRun, PermissionRequest, ProjectChatSession, RunEvent

CHROME = shutil.which("google-chrome") or shutil.which("chromium")
if os.name == "nt" and not CHROME:
    candidate = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"
    CHROME = str(candidate) if candidate.is_file() else None


def fixture(request):
    return FileResponse(Path(__file__).with_name("project-chat.browser.html").open("rb"), content_type="text/html")


def change_run(request):
    run = AgentRun.objects.get(pk=request.GET["run"])
    action = request.GET["action"]
    if action == "message":
        RunEvent.objects.create(run=run, kind="message", content="Live output\n\n**bo")
        RunEvent.objects.create(run=run, kind="message", content="ld** <script>window.injected = true</script>")
    elif action == "large":
        RunEvent.objects.create(run=run, kind="message", content="x" * 40000)
    elif action == "question":
        AgentQuestion.objects.create(run=run, message="Which **option**?", schema={
            "type": "object",
            "properties": {"answer": {"type": "string", "title": "Choose an option", "enum": ["Option A", "Option B"]}},
            "required": ["answer"],
        }, source="acp")
        run.status = AgentRun.Status.WAITING_ANSWER
        run.save(update_fields=["status"])
    elif action == "permission":
        PermissionRequest.objects.create(run=run, tool_call={}, options=[
            {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
        ])
        run.status = AgentRun.Status.WAITING
        run.save(update_fields=["status"])
    elif action == "complete":
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
    elif action == "interrupt":
        run.status = AgentRun.Status.INTERRUPTED
        run.error = "Provider context limit"
        run.save(update_fields=["status", "error"])
    return JsonResponse({"ok": True})


urlpatterns = [path("_chat_fixture/", fixture), path("_chat_change/", change_run), *app_urlpatterns]


@skipUnless(CHROME, "A Chrome or Chromium browser is required.")
@override_settings(ROOT_URLCONF=__name__, X_FRAME_OPTIONS="SAMEORIGIN")
class ProjectChatBrowserTests(StaticLiveServerTestCase):
    def test_chat_sessions_and_live_controls(self):
        endpoint = AcpEndpoint.objects.create(
            name="Chat browser ACP", worker_id="chat-browser",
            available_models=[{"id": "test:model", "name": "Test model"}],
        )
        with patch("tasks.views.project_chat.wake_scheduler"), patch("tasks.acp.MAX_CHAT_PROMPT_BYTES", 32768), tempfile.TemporaryDirectory() as profile:
            result = subprocess.run(
                [CHROME, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                 "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                 f"--user-data-dir={profile}", "--virtual-time-budget=120000", "--dump-dom",
                 f"{self.live_server_url}/_chat_fixture/"],
                capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.DOTALL)
        self.assertIsNotNone(match, result.stderr)
        self.assertEqual(match.group(1), "PASS")
        self.assertEqual(AgentQuestion.objects.get().answer, {"answer": "Option A"})
        self.assertEqual(PermissionRequest.objects.get().selected_option, "deny")
        first = ProjectChatSession.objects.get(turns__user_message="First message")
        self.assertIsNotNone(first.deleted_at)
        self.assertEqual(list(first.turns.values_list("user_message", flat=True)), ["First message", "Second message"])
        self.assertEqual((first.turns.first().run.model_id, first.turns.first().run.acp_endpoint_id), ("test:model", endpoint.pk))
        self.assertTrue(first.turns.first().run.events.filter(kind="human brave mode", content__contains="enabled").exists())
        self.assertTrue(RunEvent.objects.filter(run=first.turns.first().run, content__startswith="Live output").exists())
