"""Keep Chromium isolated from the app's Windows/.NET WebView2 test imports."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


class CommentRequestBrowserTests(unittest.TestCase):
    def test_real_chromium_request_scenarios(self):
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests",
             "-p", "comment_request_runtime_cases.py", "-v"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 8 tests", result.stderr)
