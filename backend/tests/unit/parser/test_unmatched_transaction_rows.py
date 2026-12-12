from __future__ import annotations

import ast
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from ccas.parser.bill_summary import ExtractedTransactionRows
from ccas.parser.candidate_gate import Accepted, Rejected, evaluate_candidate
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
_SHARED_LINE_API = "iter_statement_page_lines"
_SHARED_COUNT_API = "count_unmatched_transaction_lines"
_LINE_ITERATED_EXTRACTORS = frozenset(
    {
        "cathay_v1.py",
        "fubon_v1.py",
        "sinopac_v1.py",
        "taishin_v1.py",
        "ubot_v1.py",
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
        "UBOT": (ubot_extract, "12/01 12/02 SHOP 1o0"),
        "TAISHIN": (taishin_extract, "114/03/01 114/03/02 SHOP 1o0"),
        "SINOPAC": (
            sinopac_extract,
            "12/01 12/02 4300 OK SHOP 100\n12/01 12/02 4300 小計 1,000",
        ),
        "FUBON": (
            fubon_extract,
            "114/03/01 OK 114/03/02 100\n114/03/01 BAD 114/03/02 -100",
        ),
        "CATHAY": (
            cathay_extract,
            "03/01 03/02 全聯 -100\n03/01 03/02 商店繳款小計 -1,000",
        ),
        "CTBC": (ctbc_extract, "115/13/01 115/03/02 SHOP 1,000 1234"),
        "ESUN": (
            esun_extract,
            "消費明細\n03/01 03/02 SHOP TWD 100\n03/01 03/02 BAD TWD 1o0\n本期消費",
        ),
    }


_BANK_CODES = ("UBOT", "TAISHIN", "SINOPAC", "FUBON", "CATHAY", "CTBC", "ESUN")


def _unmatched_from_extractor(
    bank_code: str,
    extractor: _Extractor,
    pages: list[StatementPage],
    *,
    year: int = 2026,
    month: int = 3,
) -> int | None:
    if bank_code == "CTBC":
        _, unmatched = cast(tuple[object, int], extractor(pages))
        return cast(int, unmatched)
    if bank_code == "UBOT":
        _, unmatched = cast(tuple[object, int], extractor(pages, year, month))
        return cast(int, unmatched)
    if bank_code == "TAISHIN":
        _, unmatched = cast(tuple[object, int], extractor(pages, year))
        return cast(int, unmatched)
    extracted = extractor(pages, year, month)
    assert isinstance(extracted, ExtractedTransactionRows)
    return extracted.unmatched_row_count


@pytest.mark.parametrize("bank_code", _BANK_CODES)
def test_real_layout_extractor_counts_regex_match_rejected_by_parse_helper(
    bank_code: str,
) -> None:
    extractor, bad_row = _load_extractor_cases()[bank_code]
    pages = cast(list[StatementPage], [make_mock_page(bad_row)])
    unmatched = _unmatched_from_extractor(bank_code, extractor, pages)
    assert unmatched == 1


@pytest.mark.parametrize(
    ("extractor_name", "page_text"),
    [
        (
            "esun",
            "消費明細\n03/01 03/02 SHOP TWD 100\n"
            "03/03 03/04 AMAZON JPY 1,000\n本期消費",
        ),
        (
            "sinopac",
            "日圓\n03/01 03/02 SHOP JP 1,000\n臺幣\n03/05 03/06 4300 SHOP 100",
        ),
        (
            "ctbc",
            "115/03/01 115/03/02 消費暨收費摘要表 1,000 1234",
        ),
    ],
)
def test_deliberately_skipped_rows_are_not_unmatched(
    extractor_name: str,
    page_text: str,
) -> None:
    pages = cast(list[StatementPage], [make_mock_page(page_text)])
    year, month = 2026, 3
    if extractor_name == "esun":
        from ccas.parser.banks.esun_v1 import _extract_transactions_text

        extracted = _extract_transactions_text(pages, year, month)
        assert extracted.unmatched_row_count == 0
        assert extracted.skipped_foreign_txn_count == 1
    elif extractor_name == "sinopac":
        from ccas.parser.banks.sinopac_v1 import _extract_transactions_text

        extracted = _extract_transactions_text(pages, year, month)
        assert extracted.unmatched_row_count == 0
        assert extracted.skipped_foreign_txn_count == 1
    else:
        from ccas.parser.banks.ctbc_v1 import _extract_transactions_roc

        _, unmatched = _extract_transactions_roc(pages)
        assert unmatched == 0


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


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _function_calls_api(source: str, api_name: str) -> bool:
    module = ast.parse(source)
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and _call_name(node) == api_name:
            return True
    return False


def _function_instantiates_consumed(source: str) -> bool:
    module = ast.parse(source)
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "ConsumedStatementLines":
                return True
    return False


def _function_builds_transactions_from_finditer(source: str) -> bool:
    module = ast.parse(source)
    builds_transaction = False
    uses_finditer = False
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "finditer":
                uses_finditer = True
        if isinstance(node, ast.Call) and _call_name(node) in {
            "TransactionItem",
            "_parse_ubot_real_transaction",
            "_parse_taishin_real_transaction",
            "_parse_real_text_transaction",
            "_parse_fubon_text_transaction",
            "_parse_short_date_text_transaction",
            "_parse_roc_transaction",
            "_parse_esun_real_transaction",
            "_parse_esun_single_date_transaction",
        }:
            builds_transaction = True
    return uses_finditer and builds_transaction


def _extractor_bypasses_shared_unmatched_api(source: str) -> bool:
    return _function_builds_transactions_from_finditer(
        source
    ) and not _function_calls_api(source, _SHARED_COUNT_API)


def _extractor_satisfies_unmatched_contract(filename: str, source: str) -> bool:
    if not _function_calls_api(source, _SHARED_COUNT_API):
        return False
    if not _function_instantiates_consumed(source):
        return False
    if filename in _LINE_ITERATED_EXTRACTORS:
        return _function_calls_api(source, _SHARED_LINE_API)
    return True


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_use_shared_unmatched_detection(
    filename: str,
    function_name: str,
) -> None:
    source = _function_source(_BANKS_DIR / filename, function_name)
    assert _extractor_satisfies_unmatched_contract(filename, source), (
        f"{filename}:{function_name} must call shared unmatched counting APIs"
    )


def test_structure_check_catches_finditer_without_shared_count() -> None:
    bad = """
def _extract_custom(pages):
    for page in pages:
        for match in _RE_TXN.finditer(page.text() or ""):
            _parse_roc_transaction(match)
"""
    assert _extractor_bypasses_shared_unmatched_api(bad)
    assert not _extractor_satisfies_unmatched_contract("ctbc_v1.py", bad)


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_do_not_bypass_shared_unmatched_api(
    filename: str,
    function_name: str,
) -> None:
    source = _function_source(_BANKS_DIR / filename, function_name)
    assert not _extractor_bypasses_shared_unmatched_api(source)


def test_cathay_legacy_fallback_leaves_unmatched_not_measured() -> None:
    from ccas.parser.banks.cathay_v1 import _extract_transactions_text

    pages = cast(
        list[StatementPage],
        [make_mock_page("2026/03/01 2026/03/02 FULL FORMAT SHOP 100\n")],
    )
    extracted = _extract_transactions_text(pages, 2026, 3)
    assert extracted.rows
    assert extracted.unmatched_row_count is None


def test_ubot_legacy_fallback_leaves_unmatched_not_measured() -> None:
    from ccas.parser.banks.ubot_v1 import UbotV1Parser

    pages = cast(
        list[StatementPage],
        [make_mock_page("2026/03/01 2026/03/02 LEGACY MERCHANT 100\n")],
    )
    parser = UbotV1Parser()
    extracted = parser._extract_transactions(pages, 2026, 3)
    assert extracted.rows
    assert extracted.unmatched_row_count is None


def test_ubot_parse_indented_card_header_attaches_card_last4() -> None:
    from ccas.parser.banks.ubot_v1 import UbotV1Parser
    from ccas.parser.pages import StatementPages

    parser = UbotV1Parser()
    text = (
        "為您03月份之信用卡\n"
        "繳費截止日：2026/04/18\n"
        "本期應繳總額：NT$ 100\n"
        "  聯邦Ｍ悠遊鈦商卡 －正卡 8000\n"
        "12/30 12/26 SHOP A 100\n"
    )
    pages = cast(list[StatementPage], [make_mock_page(text)])
    result = parser.parse(StatementPages(pages, "fixture.pdf"))
    by_merchant = {txn.merchant: txn.card_last4 for txn in result.transactions}
    assert by_merchant.get("SHOP A") == "8000"


def test_esun_transaction_section_bounds_finds_in_page_date_led() -> None:
    from ccas.parser.banks.esun_v1 import _esun_transaction_section_bounds

    text = "頁首資訊\n消費明細\n雜項\n12/01 12/02 SHOP 100\n本期消費\n"
    start, end = _esun_transaction_section_bounds(text)
    section = text[start:end]
    assert "12/01 12/02 SHOP 100" in section
    assert "頁首資訊" not in section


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


def _has_unmatched_advisory(reasons: tuple[str, ...]) -> bool:
    return any("日期開頭的明細列" in reason for reason in reasons)


def test_evaluate_candidate_applies_unmatched_finding_only_without_balance_pass() -> (
    None
):
    balanced = _balanced_result(unmatched_row_count=5)
    accepted = evaluate_candidate(balanced, "rules")
    assert isinstance(accepted, Accepted)
    assert accepted.candidate.unmatched_row_count == 5
    assert not _has_unmatched_advisory(accepted.candidate.review_reasons)


@pytest.mark.parametrize(
    ("result", "expects_unmatched_advisory"),
    [
        (_balanced_result(unmatched_row_count=4), False),
        (
            ParseResult(
                bank_code="FUBON",
                billing_month="2026-03",
                total_amount=100,
                due_date=date(2026, 4, 15),
                transactions=(
                    TransactionItem(
                        trans_date=date(2026, 3, 10),
                        merchant="全聯",
                        amount=100,
                    ),
                ),
                unmatched_row_count=2,
            ),
            True,
        ),
        (
            ParseResult(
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
            ),
            True,
        ),
        (_balanced_result(unmatched_row_count=None), False),
    ],
    ids=["balance-confirmed", "balance-not-run", "balance-failed", "not-measured"],
)
def test_evaluate_candidate_unmatched_advisory_cases(
    result: ParseResult,
    expects_unmatched_advisory: bool,
) -> None:
    verdict = evaluate_candidate(result, "rules")
    if isinstance(verdict, Accepted):
        reasons = verdict.candidate.review_reasons
    else:
        assert isinstance(verdict, Rejected)
        assert verdict.candidate is not None
        reasons = verdict.candidate.review_reasons
    assert _has_unmatched_advisory(reasons) == expects_unmatched_advisory
