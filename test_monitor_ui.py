"""Include the browser-script regressions in the standard unittest run."""

import os
from pathlib import Path
import shutil
import subprocess
import unittest


class MonitorUITests(unittest.TestCase):
    def test_browser_scripts(self):
        node = shutil.which("node")
        if not node and not os.getenv("CI"):
            self.skipTest("Install Node.js to run the UI tests locally")
        self.assertIsNotNone(node, "CI requires Node.js for the UI tests")
        root = Path(__file__).resolve().parent
        scripts = sorted(root.glob("test_*_ui.cjs"))
        self.assertTrue(scripts, "No UI test files found")
        subprocess.run([node, "--test", *scripts], cwd=root, check=True, timeout=90)
