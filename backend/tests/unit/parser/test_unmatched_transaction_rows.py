from __future__ import annotations

import ast
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from ccas.parser.bill_summary import ExtractedTransactionRows
from ccas.parser.candidate_gate import Accepted, evaluate_candidate
from ccas.parser.pages import StatementPage
from ccas.parser.result import (
    ParseResult,
    StatementBalance,
    TransactionItem,
    apply_quality_findings,
    finalize_parse_result,
    quality_findings_for_unmatched_rows,
)

from .conftest import make_mock_page

_BANKS_DIR = Path(__file__).parents[3] / "src/ccas/parser/banks"
_REAL_LAYOUT_EXTRACTORS = {
    "cathay_v1.py": "_extract_transactions_text",
    "ctbc_v1.py": "_extract_transactions_roc",
    "esun_v1.py": "_extract_transactions_text",
    "fubon_v1.py": "_extract_transactions_text",
    "sinopac_v1.py": "_extract_transactions_text",
    "taishin_v1.py": "_extract_transactions_real",
    "ubot_v1.py": "_extract_transactions_real",
}
_SHARED_DETECTION_NAMES = frozenset(
    {
        "iter_statement_page_lines",
        "iter_statement_lines",
        "ConsumedStatementLines",
        "count_unmatched_transaction_lines",
    }
)


def _policy():
    from ccas.parser.unmatched_transaction_rows import UnmatchedRowPolicy

    dated = re.compile(r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\b")
    return UnmatchedRowPolicy(date_led=dated)


def test_count_unmatched_ignores_consumed_date_led_lines() -> None:
    from ccas.parser.unmatched_transaction_rows import (
        ConsumedStatementLines,
        count_unmatched_transaction_lines,
    )

    pages = cast(
        list[StatementPage],
        [make_mock_page("12/01 12/02 SHOP 100\n12/01 12/02 rogue")],
    )
    consumed = ConsumedStatementLines()
    consumed.consume(0, 0)
    assert count_unmatched_transaction_lines(pages, _policy(), consumed) == 1


def _balanced_result(*, unmatched_row_count: int | None) -> ParseResult:
    return ParseResult(
        bank_code="CATHAY",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        statement_balance=StatementBalance(carried_balance=0, new_charges=100),
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 10),
                merchant="全聯",
                amount=100,
            ),
        ),
        unmatched_row_count=unmatched_row_count,
    )


def test_unmatched_finding_none_when_count_not_measured() -> None:
    result = _balanced_result(unmatched_row_count=None)
    assert quality_findings_for_unmatched_rows(result) == ()


def test_unmatched_finding_none_when_count_zero() -> None:
    result = _balanced_result(unmatched_row_count=0)
    assert quality_findings_for_unmatched_rows(result) == ()


def test_unmatched_finding_skipped_when_balance_confirmed() -> None:
    result = _balanced_result(unmatched_row_count=3)
    assert quality_findings_for_unmatched_rows(result) == ()


def test_unmatched_finding_when_balance_not_read() -> None:
    result = ParseResult(
        bank_code="FUBON",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        transactions=(),
        unmatched_row_count=2,
    )
    findings = quality_findings_for_unmatched_rows(result)
    assert len(findings) == 1
    assert findings[0].blocking is False
    assert "2" in findings[0].reason


def test_unmatched_finding_alongside_balance_failure() -> None:
    result = ParseResult(
        bank_code="CATHAY",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        statement_balance=StatementBalance(carried_balance=0, new_charges=100),
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 10),
                merchant="全聯",
                amount=50,
            ),
        ),
        unmatched_row_count=1,
    )
    finalized = finalize_parse_result(
        apply_quality_findings(result, quality_findings_for_unmatched_rows(result)),
        method="rules",
    )
    assert any("摘要勾稽不符" in reason for reason in finalized.review_reasons)
    assert any("日期開頭的明細列" in reason for reason in finalized.review_reasons)


def test_balance_confirmed_unmatched_does_not_set_needs_review() -> None:
    before = _balanced_result(unmatched_row_count=2)
    assert before.needs_review is False
    after = finalize_parse_result(
        apply_quality_findings(before, quality_findings_for_unmatched_rows(before)),
        method="rules",
    )
    assert after.needs_review is False
    assert after.unmatched_row_count == 2


def test_table_extraction_leaves_unmatched_not_measured() -> None:
    rows = ExtractedTransactionRows.from_rows(())
    assert rows.unmatched_row_count is None


_Extractor = Callable[..., object]

_EXTRACTOR_CASES: dict[str, tuple[_Extractor, str]] = {}


def _load_extractor_cases() -> dict[str, tuple[_Extractor, str]]:
    if _EXTRACTOR_CASES:
        return _EXTRACTOR_CASES
    from ccas.parser.banks.cathay_v1 import _extract_transactions_text as cathay_extract
    from ccas.parser.banks.ctbc_v1 import _extract_transactions_roc as ctbc_extract
    from ccas.parser.banks.esun_v1 import _extract_transactions_text as esun_extract
    from ccas.parser.banks.fubon_v1 import _extract_transactions_text as fubon_extract
    from ccas.parser.banks.sinopac_v1 import (
        _extract_transactions_text as sinopac_extract,
    )
    from ccas.parser.banks.taishin_v1 import (
        _extract_transactions_real as taishin_extract,
    )
    from ccas.parser.banks.ubot_v1 import _extract_transactions_real as ubot_extract

    return {
        "UBOT": (ubot_extract, "12/01 12/02 MY MERCHANT NO AMOUNT COLUMN"),
        "TAISHIN": (taishin_extract, "114/03/01 114/03/02 UNPARSEABLE ROW"),
        "SINOPAC": (sinopac_extract, "12/01 12/02 UNPARSEABLE ROW"),
        "FUBON": (fubon_extract, "114/03/01 UNPARSEABLE 114/03/02 TWD"),
        "CATHAY": (cathay_extract, "03/01 03/02 UNPARSEABLE ROW"),
        "CTBC": (ctbc_extract, "115/03/01 115/03/02 UNPARSEABLE ROW"),
        "ESUN": (esun_extract, "03/01 03/02 UNPARSEABLE ROW"),
    }


_BANK_CODES = ("UBOT", "TAISHIN", "SINOPAC", "FUBON", "CATHAY", "CTBC", "ESUN")


@pytest.mark.parametrize("bank_code", _BANK_CODES)
def test_real_layout_extractor_counts_unmatched_date_led_line(
    bank_code: str,
) -> None:
    extractor, bad_row = _load_extractor_cases()[bank_code]
    pages = cast(list[StatementPage], [make_mock_page(bad_row)])
    year, month = 2026, 3
    if bank_code == "CTBC":
        _, unmatched = cast(tuple[object, int], extractor(pages))
    elif bank_code == "UBOT":
        _, unmatched = cast(tuple[object, int], extractor(pages, year, month))
    elif bank_code == "TAISHIN":
        _, unmatched = cast(tuple[object, int], extractor(pages, year))
    else:
        extracted = extractor(pages, year, month)
        assert isinstance(extracted, ExtractedTransactionRows)
        unmatched = extracted.unmatched_row_count
    assert unmatched == 1


def _function_source(path: Path, name: str) -> str:
    text = path.read_text()
    module = ast.parse(text, filename=str(path))
    for node in ast.walk(module):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            segment = ast.get_source_segment(text, node)
            assert segment is not None
            return segment
    raise AssertionError(f"{path.name} missing {name}")


def _for_iterates_statement_lines(loop: ast.For) -> bool:
    for node in ast.walk(loop.iter):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"split", "splitlines"}:
                return True
        if isinstance(node, ast.Name) and node.id == "lines":
            return True
    return False


def _loop_builds_transactions(loop: ast.For) -> bool:
    for node in ast.walk(loop):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {
                "TransactionItem",
                "_parse_ubot_real_transaction",
                "_parse_taishin_real_transaction",
                "_parse_real_text_transaction",
                "_parse_fubon_text_transaction",
                "_parse_short_date_text_transaction",
                "_parse_roc_transaction",
            }:
                return True
    return False


def _split_line_iteration_without_shared_detection(source: str) -> bool:
    module = ast.parse(source)
    for node in ast.walk(module):
        if not isinstance(node, ast.For):
            continue
        if not _for_iterates_statement_lines(node):
            continue
        if _loop_builds_transactions(node) and not any(
            name in source for name in _SHARED_DETECTION_NAMES
        ):
            return True
    return False


def _function_uses_shared_line_iteration(source: str) -> bool:
    return not _split_line_iteration_without_shared_detection(source)


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_use_shared_unmatched_detection(
    filename: str,
    function_name: str,
) -> None:
    source = _function_source(_BANKS_DIR / filename, function_name)
    assert _function_uses_shared_line_iteration(source), (
        f"{filename}:{function_name} must iterate via shared statement-line helpers"
    )


def test_structure_check_catches_deliberate_violation() -> None:
    bad = """
def _extract_custom(pages):
    for page in pages:
        for line in (page.text() or "").split("\\n"):
            _parse_ubot_real_transaction(line)
"""
    assert _split_line_iteration_without_shared_detection(bad)


def test_ubot_parse_resets_card_last4_per_page() -> None:
    from ccas.parser.banks.ubot_v1 import UbotV1Parser

    page1 = "聯邦Ｍ悠遊鈦商卡 －正卡 8000\n12/30 12/26 SHOP A 100\n"
    page2 = "12/30 12/26 SHOP B 200\n"
    pages = cast(
        list[StatementPage],
        [make_mock_page(page1), make_mock_page(page2)],
    )
    parser = UbotV1Parser()
    extracted = parser._extract_transactions(pages, 2026, 1)
    assert len(extracted.rows) == 2
    by_merchant = {t.merchant: t.card_last4 for t in extracted.rows}
    assert by_merchant["SHOP A"] == "8000"
    assert by_merchant["SHOP B"] is None


def test_evaluate_candidate_applies_unmatched_finding_only_without_balance_pass() -> (
    None
):
    balanced = _balanced_result(unmatched_row_count=5)
    accepted = evaluate_candidate(balanced, "rules")
    assert isinstance(accepted, Accepted)
    assert accepted.candidate.unmatched_row_count == 5
    assert not any(
        "日期開頭的明細列" in reason for reason in accepted.candidate.review_reasons
    )
