"""Snapshot comparison tests use synthetic JSON, never a real statement."""

import ast
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND_SRC = ROOT / "backend" / "src"


def with_backend_src():
    if str(BACKEND_SRC) not in sys.path:
        sys.path.insert(0, str(BACKEND_SRC))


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

    def test_clean_diff_ignores_summary_and_ignored_keys(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())
        (self.base / "_summary.json").write_text('{"DEMO": 1}', encoding="utf-8")
        (self.new / "_summary.json").write_text('{"DEMO": 2}', encoding="utf-8")

        code, out = self.run_diff()
        self.assertEqual(code, 0)
        self.assertIn("0 of 1 files differ", out)

        self.write(self.new, "a.json", record(statement_balance={"carried_balance": 5}))
        code, _ = self.run_diff("--ignore-key", "statement_balance")
        self.assertEqual(code, 0)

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

    def test_file_present_on_one_side_only_is_a_difference(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())
        self.write(self.new, "b.json", record())

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertIn("only in new: DEMO/b.json", out)

    def test_diff_errors_on_empty_baseline_or_unreadable_json(self):
        with self.subTest("empty baseline"):
            self.base.mkdir()
            self.write(self.new, "a.json", record())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code, _ = self.run_diff()
            self.assertEqual(code, 2)
            self.assertIn("no snapshot files", err.getvalue())

        with self.subTest("unreadable json"):
            self.write(self.base, "a.json", record())
            (self.new / "DEMO" / "a.json").write_text('{"bank": ', encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code, _ = self.run_diff()
            self.assertEqual(code, 2)
            self.assertIn("DEMO/a.json", err.getvalue())

    def test_structural_and_type_differences_are_detected(self):
        cases = [
            ("empty object", {"summary": {}}, {}, "summary {} -> (absent)"),
            ("list losing empty object", {"rows": [{"a": 1}, {}]}, {"rows": [{"a": 1}]}, None),
            ("bool vs int", {"needs_review": False}, {"needs_review": 0}, "needs_review false -> 0"),
        ]
        for label, left, right, expected in cases:
            with self.subTest(label):
                self.write(self.base, "a.json", left)
                self.write(self.new, "a.json", right)
                code, out = self.run_diff()
                self.assertEqual(code, 1)
                if expected is not None:
                    self.assertIn(expected, out)

    def test_long_values_with_a_shared_prefix_stay_separate(self):
        prefix = ["x" * 200]
        for name, tail in (("a.json", "one"), ("b.json", "two")):
            self.write(self.base, name, {"reasons": prefix})
            self.write(self.new, name, {"reasons": [*prefix, tail]})

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertEqual(sum("DEMO reasons" in line for line in out.splitlines()), 2)


class RunTests(unittest.TestCase):
    def test_run_refuses_invalid_inputs_and_unsafe_output_dirs(self):
        with self.subTest("staging without pdfs"), tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            (staging / "DEMO").mkdir(parents=True)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = module().main(
                    ["run", "--staging", str(staging), "--out", str(Path(tmp) / "out")]
                )
            self.assertEqual(code, 2)
            self.assertIn("no PDFs", err.getvalue())

        with self.subTest("output inside repo"), tempfile.TemporaryDirectory() as tmp:
            staging = self.staging(tmp)
            value = module()
            value.ROOT = (Path(tmp) / "repo").resolve()
            out = value.ROOT / "snap"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = value.run(staging, out, 1)
            self.assertEqual(code, 2)
            self.assertIn("outside the repository", err.getvalue())
            self.assertFalse(out.exists())

        with self.subTest("non-empty output dir"), tempfile.TemporaryDirectory() as tmp:
            staging = self.staging(tmp)
            out = Path(tmp) / "out"
            out.mkdir()
            (out / "stale.json").write_text("{}", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = module().run(staging, out, 1, snapshot=parsed)
            self.assertEqual(code, 2)
            self.assertIn("not empty", err.getvalue())

    def test_run_writes_one_file_per_pdf_and_a_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = self.staging(tmp)
            out = Path(tmp) / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                code = module().run(staging, out, 1, snapshot=parsed)

            self.assertEqual(code, 0)
            written = json.loads((out / "DEMO" / "a.json").read_text("utf-8"))
            self.assertEqual(written["candidates"][0]["result"], {"total_amount": 1})
            summary = json.loads((out / "_summary.json").read_text("utf-8"))
            self.assertEqual(summary, {"DEMO": {"failed": 0, "parsed": 1, "pdfs": 1}})

    def test_bank_whose_every_pdf_failed_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = self.staging(tmp)
            out = Path(tmp) / "out"
            err = io.StringIO()
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(err),
            ):
                code = module().run(staging, out, 1, snapshot=failed)

            self.assertEqual(code, 2)
            self.assertIn("DEMO: all 1 PDFs failed", err.getvalue())
            self.assertTrue((out / "DEMO" / "a.json").exists())

    @staticmethod
    def staging(tmp):
        staging = Path(tmp) / "staging"
        (staging / "DEMO").mkdir(parents=True)
        (staging / "DEMO" / "a.pdf").write_bytes(b"")
        return staging


def parsed(job):
    bank, pdf = job
    return bank, Path(pdf).stem, {"candidates": [{"result": {"total_amount": 1}}]}


def failed(job):
    bank, pdf = job
    return bank, Path(pdf).stem, {"candidates": [{"parse": {"error": "boom"}}]}


class SnapshotStructureTests(unittest.TestCase):
    def test_snapshot_script_does_not_finalize_or_apply_quality_directly(self):
        tree = ast.parse((ROOT / "scripts" / "parse_snapshot.py").read_text("utf-8"))
        forbidden = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.module != "ccas.parser.result":
                continue
            for alias in node.names:
                if alias.name == "assess_parse_result":
                    forbidden.add(alias.name)
        self.assertEqual(forbidden, set())


if __name__ == "__main__":
    unittest.main()
