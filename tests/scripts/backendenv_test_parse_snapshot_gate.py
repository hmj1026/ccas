"""The snapshot script records the candidate gate's verdict for each parser.

Needs the backend environment (imports ccas.parser): runs only in the
`backend` group of tests/scripts/run_python_tests.py, never under the system
python3, so it has nothing to skip.
"""

import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest import mock

from test_parse_snapshot import module, with_backend_src

with_backend_src()

import ccas.parser.banks  # noqa: E402, F401
from ccas.parser.base import BankParser  # noqa: E402
from ccas.parser.pages import StatementPages  # noqa: E402
from ccas.parser.result import (  # noqa: E402
    ParseResult,
    QualityFinding,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.zero_balance import ZeroBalanceStatement  # noqa: E402


class GateSnapshotTests(unittest.TestCase):
    @staticmethod
    @contextmanager
    def single_parser_job(parser):
        pdf_path = Path("/tmp/snapshot-gate-test.pdf")
        page = mock.MagicMock()
        page.text.return_value = ""
        pages = StatementPages([page], source_name=pdf_path.name)

        @contextmanager
        def open_pages(_path):
            yield pages

        registry = mock.Mock()
        registry.resolve.return_value = [parser]

        with (
            mock.patch("ccas.parser.registry.registry", registry),
            mock.patch("ccas.parser.pages.open_statement_pages", open_pages),
        ):
            yield module()._snapshot_one(("DEMO", str(pdf_path)))

    def test_rules_candidate_with_gate_unmatched_row_finding_records_needs_review(self):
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
