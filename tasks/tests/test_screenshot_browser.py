import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.http import FileResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path
from PIL import Image

from flamethrower.urls import urlpatterns as app_urlpatterns
from ..models import Task


CHROME = shutil.which("google-chrome") or shutil.which("chromium")
if os.name == "nt" and not CHROME:
    candidate = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"
    CHROME = str(candidate) if candidate.is_file() else None


def workflow_fixture(request):
    return FileResponse(
        Path(__file__).with_name("screenshot-workflow.browser.html").open("rb"),
        content_type="text/html",
    )


urlpatterns = [path("_screenshot_workflow/", workflow_fixture), *app_urlpatterns]


@skipUnless(CHROME, "A Chrome or Chromium browser is required.")
class ScreenshotBrowserTests(SimpleTestCase):
    def test_request_and_conversation_composer(self):
        fixture = Path(__file__).with_name("screenshot-composer.browser.html").resolve()
        with tempfile.TemporaryDirectory() as profile:
            result = subprocess.run(
                [CHROME, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                 f"--user-data-dir={profile}", "--virtual-time-budget=60000", "--dump-dom", fixture.as_uri()],
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.DOTALL)
        self.assertIsNotNone(match, result.stderr)
        self.assertEqual(match.group(1), "PASS")


@skipUnless(CHROME, "A Chrome or Chromium browser is required.")
@override_settings(
    ROOT_URLCONF=__name__,
    X_FRAME_OPTIONS="SAMEORIGIN",
    LOCAL_API_TOKEN="test-token-with-at-least-thirty-two-characters",
)
class ScreenshotWorkflowTests(StaticLiveServerTestCase):
    def test_browser_submissions_reach_server(self):
        with tempfile.TemporaryDirectory() as media, tempfile.TemporaryDirectory() as profile:
            with override_settings(MEDIA_ROOT=media):
                result = subprocess.run(
                    [CHROME, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                     "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                     f"--user-data-dir={profile}", "--virtual-time-budget=60000", "--dump-dom",
                     f"{self.live_server_url}/_screenshot_workflow/"],
                    capture_output=True, text=True, timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.DOTALL)
                self.assertIsNotNone(match, result.stderr)
                self.assertEqual(match.group(1), "PASS")

                task = Task.objects.get(title="Browser screenshot workflow")
                self.assertEqual(task.version, 1)
                self.assertIn("Area 1: Edited area", task.request)
                self.assertNotIn("Created area", task.request)
                root = task.comments.get(subject="Annotated feedback")
                clarification = task.comments.get(subject="Clarification")
                text_reply = task.comments.get(body="The upper control.")
                image_reply = task.comments.get(subject="Re: Clarification", attachment__isnull=False)
                self.assertEqual(clarification.reply_to_id, root.pk)
                self.assertEqual(text_reply.reply_to_id, clarification.pk)
                self.assertEqual(image_reply.reply_to_id, clarification.pk)
                self.assertIn("Area 1: Feedback area", root.body)
                self.assertIn("Area 1: Reply area", image_reply.body)
                self.assertTrue(task.comments.filter(subject="Text only", body="Plain feedback", attachment__isnull=True).exists())
                text_task = Task.objects.get(title="Browser text-only workflow")
                self.assertEqual((text_task.request, text_task.version), ("Edited plain request", 1))
                self.assertFalse(text_task.visual_attachments.exists())
                for attachment in (task.visual_attachments.get(comment__isnull=True), root.attachment, image_reply.attachment):
                    with Image.open(attachment.image.path) as image:
                        self.assertEqual((image.format, image.size), ("PNG", (200, 120)))
                        red, green, blue = image.convert("RGB").getpixel((20, 20))
                        self.assertGreater(red, 100)
                        self.assertLess(green, 100)
                        self.assertLess(blue, 100)
