"""The Python test runner fails a run that skipped a test or ran nothing."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "run_python_tests.py"

PASSING = """
import unittest

class T(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
"""

SKIPPING = """
import unittest

class T(unittest.TestCase):
    def test_needs_env(self):
        self.skipTest("backend venv required")
"""


class RunnerTests(unittest.TestCase):
    def run_group(self, group, files):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in files.items():
                (Path(tmp) / name).write_text(body, "utf-8")
            return subprocess.run(
                [sys.executable, str(RUNNER), group, tmp],
                capture_output=True,
                text=True,
                check=False,
            )

    def test_passing_tests_exit_zero(self):
        done = self.run_group("standalone", {"test_a.py": PASSING})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_skipped_test_fails_the_run_and_names_the_test_and_the_fix(self):
        done = self.run_group(
            "standalone", {"test_a.py": PASSING, "test_b.py": SKIPPING}
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("test_b.T.test_needs_env: backend venv required", done.stderr)
        self.assertIn("backendenv_test_<name>.py", done.stderr)

    def test_each_group_runs_only_its_own_files(self):
        files = {"test_a.py": PASSING, "backendenv_test_b.py": SKIPPING}
        self.assertEqual(self.run_group("standalone", files).returncode, 0)
        self.assertEqual(self.run_group("backend", files).returncode, 1)

    def test_group_that_runs_no_test_is_an_error(self):
        done = self.run_group("backend", {"test_a.py": PASSING})
        self.assertEqual(done.returncode, 1)
        self.assertIn("no backendenv_test_*.py tests ran", done.stderr)

    def test_unknown_group_is_a_usage_error(self):
        done = self.run_group("everything", {"test_a.py": PASSING})
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
