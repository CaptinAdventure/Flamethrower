import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase


CHROME = shutil.which("google-chrome") or shutil.which("chromium")
if os.name == "nt" and not CHROME:
    candidate = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"
    CHROME = str(candidate) if candidate.is_file() else None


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
