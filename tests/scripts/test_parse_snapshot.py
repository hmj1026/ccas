"""Snapshot comparison tests use synthetic JSON, never a real statement."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def module():
    spec = importlib.util.spec_from_file_location(
        "parse_snapshot", ROOT / "scripts/parse_snapshot.py"
    )
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def record(**result):
    base = {"total_amount": 100, "needs_review": False, "review_reasons": []}
    return {"bank": "DEMO", "candidates": [{"version": "v1", "result": base | result}]}


class DiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / "base"
        self.new = Path(self.tmp.name) / "new"

    def write(self, root, name, value):
        target = root / "DEMO" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(value), encoding="utf-8")

    def run_diff(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module().main(["diff", str(self.base), str(self.new), *extra])
        return code, out.getvalue()

    def test_identical_snapshots_exit_zero(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())

        code, out = self.run_diff()

        self.assertEqual(code, 0)
        self.assertIn("0 of 1 files differ", out)

    def test_changed_value_is_grouped_by_field_and_counted(self):
        for name in ("a.json", "b.json"):
            self.write(self.base, name, record())
            self.write(self.new, name, record(total_amount=250))
        self.write(self.base, "c.json", record())
        self.write(self.new, "c.json", record())

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertIn("2 of 3 files differ", out)
        self.assertIn("2 DEMO candidates[0].result.total_amount 100 -> 250", out)

    def test_ignored_key_is_dropped_at_any_depth(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record(statement_balance={"carried_balance": 5}))

        code, _ = self.run_diff("--ignore-key", "statement_balance")

        self.assertEqual(code, 0)

    def test_file_present_on_one_side_only_is_a_difference(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())
        self.write(self.new, "b.json", record())

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertIn("only in new: DEMO/b.json", out)

    def test_summary_file_is_not_compared(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())
        (self.base / "_summary.json").write_text('{"DEMO": 1}', encoding="utf-8")
        (self.new / "_summary.json").write_text('{"DEMO": 2}', encoding="utf-8")

        code, _ = self.run_diff()

        self.assertEqual(code, 0)

    def test_empty_baseline_is_an_error_not_a_clean_diff(self):
        self.base.mkdir()
        self.write(self.new, "a.json", record())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.run_diff()

        self.assertEqual(code, 2)
        self.assertIn("no snapshot files", err.getvalue())


class RunTests(unittest.TestCase):
    def test_staging_without_pdfs_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            (staging / "DEMO").mkdir(parents=True)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = module().main(
                    ["run", "--staging", str(staging), "--out", str(Path(tmp) / "out")]
                )

        self.assertEqual(code, 2)
        self.assertIn("no PDFs", err.getvalue())

    def test_output_inside_the_repository_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            (staging / "DEMO").mkdir(parents=True)
            (staging / "DEMO" / "a.pdf").write_bytes(b"")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = module().main(
                    ["run", "--staging", str(staging), "--out", str(ROOT / "snap")]
                )

        self.assertEqual(code, 2)
        self.assertIn("outside the repository", err.getvalue())
        self.assertFalse((ROOT / "snap").exists())


if __name__ == "__main__":
    unittest.main()
