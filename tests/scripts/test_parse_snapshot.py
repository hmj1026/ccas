"""Snapshot comparison tests use synthetic JSON, never a real statement."""

import ast
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest import mock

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

    def test_empty_object_appearing_is_a_difference(self):
        self.write(self.base, "a.json", {"summary": {}})
        self.write(self.new, "a.json", {})

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertIn("summary {} -> (absent)", out)

    def test_list_losing_an_empty_object_is_a_difference(self):
        self.write(self.base, "a.json", {"rows": [{"a": 1}, {}]})
        self.write(self.new, "a.json", {"rows": [{"a": 1}]})

        code, _ = self.run_diff()

        self.assertEqual(code, 1)

    def test_boolean_and_number_are_different_values(self):
        self.write(self.base, "a.json", {"needs_review": False})
        self.write(self.new, "a.json", {"needs_review": 0})

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertIn("needs_review false -> 0", out)

    def test_long_values_with_a_shared_prefix_stay_separate(self):
        prefix = ["x" * 200]
        for name, tail in (("a.json", "one"), ("b.json", "two")):
            self.write(self.base, name, {"reasons": prefix})
            self.write(self.new, name, {"reasons": [*prefix, tail]})

        code, out = self.run_diff()

        self.assertEqual(code, 1)
        self.assertEqual(sum("DEMO reasons" in line for line in out.splitlines()), 2)

    def test_unreadable_snapshot_is_an_error_not_a_difference(self):
        self.write(self.base, "a.json", record())
        self.write(self.new, "a.json", record())
        (self.new / "DEMO" / "a.json").write_text('{"bank": ', encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.run_diff()

        self.assertEqual(code, 2)
        self.assertIn("DEMO/a.json", err.getvalue())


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

    def test_output_directory_with_earlier_files_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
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


class GateSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._backend_ready = False
        venv = BACKEND_SRC.parent / ".venv"
        if not venv.is_dir():
            return
        with_backend_src()
        try:
            import pdfplumber  # noqa: F401
        except ImportError:
            return
        cls._backend_ready = True

    def setUp(self):
        if not self._backend_ready:
            self.skipTest("backend venv with parser dependencies required")

    @staticmethod
    @contextmanager
    def single_parser_job(parser):
        from ccas.parser.pages import StatementPages

        pdf_path = Path("/tmp/snapshot-gate-test.pdf")
        page = mock.MagicMock()
        page.text.return_value = ""
        pages = StatementPages([page], source_name=pdf_path.name)

        @contextmanager
        def open_pages(_path):
            yield pages

        registry = mock.Mock()
        registry.resolve.return_value = [parser]
        import ccas.parser.banks  # noqa: F401

        with (
            mock.patch("ccas.parser.registry.registry", registry),
            mock.patch("ccas.parser.pages.open_statement_pages", open_pages),
        ):
            yield module()._snapshot_one(("DEMO", str(pdf_path)))

    def test_rules_candidate_with_gate_unmatched_row_finding_records_needs_review(self):
        from ccas.parser.base import BankParser
        from ccas.parser.pages import StatementPages
        from ccas.parser.result import (
            ParseResult,
            QualityFinding,
            StatementBalance,
            TransactionItem,
        )

        advisory = "DEMO 有 1 筆交易的商家名稱無法辨識"

        class DemoParser(BankParser):
            bank_code = "DEMO"
            version = "v1"

            def can_parse(self, pages: StatementPages) -> bool:
                return True

            def parse(self, pages: StatementPages) -> ParseResult:
                return ParseResult(
                    bank_code="DEMO",
                    billing_month="2026-03",
                    total_amount=100,
                    due_date=date(2026, 4, 15),
                    statement_balance=StatementBalance(
                        carried_balance=0, new_charges=100
                    ),
                    transactions=(
                        TransactionItem(
                            trans_date=date(2026, 3, 10),
                            merchant="全聯",
                            amount=100,
                        ),
                    ),
                )

            def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
                return (QualityFinding(advisory, blocking=False),)

        parser = DemoParser()
        with (
            mock.patch.object(parser, "can_parse", wraps=parser.can_parse) as can_parse,
            self.single_parser_job(parser) as (_bank, _stem, record),
        ):
            entry = record["candidates"][0]

        can_parse.assert_called_once()
        self.assertIs(entry["can_parse"], True)
        self.assertEqual(entry["verdict"], "Accepted")
        self.assertTrue(entry["result"]["needs_review"])
        self.assertIn(advisory, entry["result"]["review_reasons"])

    def test_zero_balance_statement_records_zero_balance_verdict(self):
        from ccas.parser.base import BankParser
        from ccas.parser.pages import StatementPages
        from ccas.parser.zero_balance import ZeroBalanceStatement

        class ZeroBalanceDemoParser(BankParser):
            bank_code = "DEMO"
            version = "v1"

            def can_parse(self, pages: StatementPages) -> bool:
                return True

            def parse(self, pages: StatementPages):
                raise ZeroBalanceStatement(
                    "zero-balance historical bill", reason="測試零結帳單略過"
                )

        with self.single_parser_job(ZeroBalanceDemoParser()) as (_bank, _stem, record):
            entry = record["candidates"][0]

        self.assertEqual(entry["verdict"], "ZeroBalance")
        self.assertNotIn("parse", entry)
        self.assertIn("reason", entry)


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
                if alias.name in (
                    "apply_quality_findings",
                    "finalize_parse_result",
                ):
                    forbidden.add(alias.name)
        self.assertEqual(forbidden, set())


if __name__ == "__main__":
    unittest.main()
