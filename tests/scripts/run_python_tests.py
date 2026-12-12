#!/usr/bin/env python3
"""Run the Python tests under tests/scripts; a skipped test fails the run.

Usage: python3 tests/scripts/run_python_tests.py <standalone|backend>

  standalone  every test_*.py; needs only the system python3. Run by
              scripts/pre-push.sh and the CI job `scripts-checks`.
  backend     every backendenv_test_*.py; needs the backend project's
              dependencies. Run through `uv run` by a test_*.sh marked
              "# requires-backend-env".

A test that skips itself when its environment is missing reports success in
the one job meant to enforce it. Put a test in the group whose environment it
needs instead of skipping it.
"""

import sys
import unittest
from pathlib import Path

PATTERNS = {"standalone": "test_*.py", "backend": "backendenv_test_*.py"}


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or argv[1] not in PATTERNS:
        print(
            "ERROR: usage: run_python_tests.py <standalone|backend> [tests-dir]"
            f" (got {argv[1:]})",
            file=sys.stderr,
        )
        return 2
    group = argv[1]
    tests_dir = Path(argv[2]) if len(argv) == 3 else Path(__file__).resolve().parent
    suite = unittest.defaultTestLoader.discover(
        str(tests_dir), pattern=PATTERNS[group]
    )
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if result.testsRun == 0:
        print(
            f"ERROR: no {PATTERNS[group]} tests ran in group '{group}'"
            f" under {tests_dir}",
            file=sys.stderr,
        )
        return 1
    if result.skipped:
        print(
            f"ERROR: {len(result.skipped)} skipped test(s) in group '{group}';"
            " a skipped test enforces nothing:",
            file=sys.stderr,
        )
        for test, reason in result.skipped:
            print(f"  {test.id()}: {reason}", file=sys.stderr)
        print(
            "Fix: remove the skip. If the test needs the backend environment,"
            " move it to tests/scripts/backendenv_test_<name>.py, which"
            " `run_python_tests.py backend` runs under `uv run`"
            " (see tests/scripts/test_parse_snapshot_gate.sh).",
            file=sys.stderr,
        )
        return 1
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
