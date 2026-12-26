from __future__ import annotations

import ast
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import NamedTuple, cast

import pytest

from ccas.parser.bill_summary import ExtractedTransactionRows
from ccas.parser.candidate_gate import Accepted, Rejected, evaluate_candidate
from ccas.parser.pages import StatementPage
from ccas.parser.result import (
    ParseResult,
    QualityFinding,
    StatementBalance,
    TransactionItem,
    assess_parse_result,
)

from .conftest import make_mock_page


def _unmatched_findings(result: ParseResult) -> tuple[QualityFinding, ...]:
    """Unmatched-row findings the single assessment adds."""
    assessed = assess_parse_result(result, method="rules").result
    return tuple(
        finding for finding in assessed.findings if "日期開頭的明細列" in finding.reason
    )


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
_SHARED_MODULE = "ccas.parser.unmatched_transaction_rows"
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
    assert _unmatched_findings(result) == ()


def test_unmatched_finding_none_when_count_zero() -> None:
    result = _balanced_result(unmatched_row_count=0)
    assert _unmatched_findings(result) == ()


def test_unmatched_finding_skipped_when_balance_confirmed() -> None:
    result = _balanced_result(unmatched_row_count=3)
    assert _unmatched_findings(result) == ()


def test_unmatched_finding_when_balance_not_read() -> None:
    result = ParseResult(
        bank_code="FUBON",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        transactions=(),
        unmatched_row_count=2,
    )
    findings = _unmatched_findings(result)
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
    finalized = assess_parse_result(result, method="rules").result
    assert any("摘要勾稽不符" in reason for reason in finalized.review_reasons)
    assert any("日期開頭的明細列" in reason for reason in finalized.review_reasons)


def test_balance_confirmed_unmatched_does_not_set_needs_review() -> None:
    before = _balanced_result(unmatched_row_count=2)
    assert before.needs_review is False
    after = assess_parse_result(before, method="rules").result
    assert after.needs_review is False
    assert after.unmatched_row_count == 2


def test_table_extraction_leaves_unmatched_not_measured() -> None:
    rows = ExtractedTransactionRows.from_rows(())
    assert rows.unmatched_row_count is None


_Extractor = Callable[..., object]


class _ExtractorCase(NamedTuple):
    extractor: _Extractor
    page_text: str
    bad_row: str
    row_matches: Callable[[str], bool]


_EXTRACTOR_CASES: dict[str, _ExtractorCase] = {}


def _load_extractor_cases() -> dict[str, _ExtractorCase]:
    if _EXTRACTOR_CASES:
        return _EXTRACTOR_CASES
    from ccas.parser.banks import esun_v1, sinopac_v1, taishin_v1, ubot_v1
    from ccas.parser.banks.cathay_v1 import _cathay_short_date_row_match
    from ccas.parser.banks.cathay_v1 import _extract_transactions_text as cathay_extract
    from ccas.parser.banks.ctbc_v1 import _RE_TRANSACTION_LINE_ROC
    from ccas.parser.banks.ctbc_v1 import _extract_transactions_roc as ctbc_extract
    from ccas.parser.banks.esun_v1 import _extract_transactions_text as esun_extract
    from ccas.parser.banks.fubon_v1 import _RE_FUBON_TRANSACTION_LINE
    from ccas.parser.banks.fubon_v1 import _extract_transactions_text as fubon_extract
    from ccas.parser.banks.sinopac_v1 import (
        _extract_transactions_text as sinopac_extract,
    )
    from ccas.parser.banks.taishin_v1 import (
        _extract_transactions_real as taishin_extract,
    )
    from ccas.parser.banks.ubot_v1 import _extract_transactions_real as ubot_extract

    def ubot_row(line: str) -> bool:
        return ubot_v1._RE_UBOT_TXN_REAL.match(line) is not None

    def taishin_row(line: str) -> bool:
        return taishin_v1._RE_TAISHIN_TXN_REAL.match(line) is not None

    def sinopac_row(line: str) -> bool:
        return sinopac_v1._RE_SINOPAC_REAL_TXN.match(line) is not None

    def fubon_row(line: str) -> bool:
        return _RE_FUBON_TRANSACTION_LINE.match(line.strip()) is not None

    def cathay_row(line: str) -> bool:
        return _cathay_short_date_row_match(line) is not None

    def ctbc_row(line: str) -> bool:
        return _RE_TRANSACTION_LINE_ROC.search(line) is not None

    def esun_row(line: str) -> bool:
        return (
            esun_v1._RE_ESUN_TXN_LINE.match(line) is not None
            or esun_v1._RE_ESUN_TXN_SINGLE_DATE.match(line) is not None
        )

    # Each bad_row matches the bank's row regex but its parse helper returns
    # None (verified against the helper bodies), so it exercises case (B).
    return {
        # month 13/day 45 is not a calendar date: parse_mmdd_loose -> None
        "UBOT": _ExtractorCase(
            ubot_extract,
            "12/01 12/02 SHOP 100\n13/45 12/02 SHOP 100",
            "13/45 12/02 SHOP 100",
            ubot_row,
        ),
        # ROC month 13: parse_slash_date -> None
        "TAISHIN": _ExtractorCase(
            taishin_extract,
            "114/03/01 114/03/02 SHOP 100\n114/13/01 114/03/02 SHOP 100",
            "114/13/01 114/03/02 SHOP 100",
            taishin_row,
        ),
        # summary marker 小計 in the merchant field
        "SINOPAC": _ExtractorCase(
            sinopac_extract,
            "12/01 12/02 4300 OK SHOP 100\n12/01 12/02 4300 小計 1,000",
            "12/01 12/02 4300 小計 1,000",
            sinopac_row,
        ),
        # negative amount without a refund merchant is dropped
        "FUBON": _ExtractorCase(
            fubon_extract,
            "114/03/01 OK 114/03/02 100\n114/03/01 BAD 114/03/02 -100",
            "114/03/01 BAD 114/03/02 -100",
            fubon_row,
        ),
        # 繳款小計 summary marker in the merchant field
        "CATHAY": _ExtractorCase(
            cathay_extract,
            "03/01 03/02 全聯 -100\n03/01 03/02 商店繳款小計 -1,000",
            "03/01 03/02 商店繳款小計 -1,000",
            cathay_row,
        ),
        # ROC month 13: _roc_to_date raises ValueError -> None
        "CTBC": _ExtractorCase(
            ctbc_extract,
            "115/13/01 115/03/02 SHOP 1,000 1234",
            "115/13/01 115/03/02 SHOP 1,000 1234",
            ctbc_row,
        ),
        # 本期 summary marker in the merchant field (both ESUN helpers drop it)
        "ESUN": _ExtractorCase(
            esun_extract,
            "消費明細\n03/01 03/02 SHOP TWD 100\n"
            "03/01 03/02 本期合計 TWD 100\n本期消費",
            "03/01 03/02 本期合計 TWD 100",
            esun_row,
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
    if bank_code == "ESUN":
        rows = extractor(pages, date(year, month, 31))
        assert isinstance(rows, ExtractedTransactionRows)
        return rows.unmatched_row_count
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
    case = _load_extractor_cases()[bank_code]
    # Guard against fixture drift: a line that fails the row regex would be
    # counted by path (A) and silently stop covering path (B).
    assert case.row_matches(case.bad_row), (
        f"{bank_code} fixture line {case.bad_row!r} does not match the bank row regex"
    )
    pages = cast(list[StatementPage], [make_mock_page(case.page_text)])
    unmatched = _unmatched_from_extractor(bank_code, case.extractor, pages)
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

        extracted = _extract_transactions_text(pages, date(year, month, 31))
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


def _shared_api_local_names(module_source: str, api_name: str) -> set[str]:
    """Local names under which the module imports the shared API (aliases kept)."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(module_source)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == _SHARED_MODULE
        ):
            for alias in node.names:
                if alias.name == api_name:
                    names.add(alias.asname or alias.name)
    return names


def _module_rebinds_name(module_source: str, name: str) -> bool:
    """True if the module defines or assigns ``name`` or imports it from elsewhere."""
    for node in ast.walk(ast.parse(module_source)):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        ):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name) and sub.id == name:
                        return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == _SHARED_MODULE:
                continue
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == name:
                    return True
    return False


def _function_calls_api(source: str, api_name: str, module_source: str) -> bool:
    local_names = _shared_api_local_names(module_source, api_name)
    if not local_names:
        return False
    if any(_module_rebinds_name(module_source, name) for name in local_names):
        return False
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in local_names
        ):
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


def _extractor_bypasses_shared_unmatched_api(source: str, module_source: str) -> bool:
    return _function_builds_transactions_from_finditer(
        source
    ) and not _function_calls_api(source, _SHARED_COUNT_API, module_source)


def _extractor_satisfies_unmatched_contract(
    filename: str, source: str, module_source: str
) -> bool:
    if not _function_calls_api(source, _SHARED_COUNT_API, module_source):
        return False
    if not _function_instantiates_consumed(source):
        return False
    if filename in _LINE_ITERATED_EXTRACTORS:
        return _function_calls_api(source, _SHARED_LINE_API, module_source)
    return True


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_use_shared_unmatched_detection(
    filename: str,
    function_name: str,
) -> None:
    path = _BANKS_DIR / filename
    source = _function_source(path, function_name)
    assert _extractor_satisfies_unmatched_contract(
        filename, source, path.read_text()
    ), f"{filename}:{function_name} must call shared unmatched counting APIs"


_IMPORT_SHARED = (
    f"from {_SHARED_MODULE} import "
    f"{_SHARED_COUNT_API}, {_SHARED_LINE_API}, ConsumedStatementLines\n"
)


def test_structure_check_catches_finditer_without_shared_count() -> None:
    bad = """
def _extract_custom(pages):
    for page in pages:
        for match in _RE_TXN.finditer(page.text() or ""):
            _parse_roc_transaction(match)
"""
    module_source = _IMPORT_SHARED + bad
    assert _extractor_bypasses_shared_unmatched_api(bad, module_source)
    assert not _extractor_satisfies_unmatched_contract("ctbc_v1.py", bad, module_source)


_COUNTING_FUNCTION = f"""
def _extract_custom(pages):
    consumed = ConsumedStatementLines()
    for _ in {_SHARED_LINE_API}(pages):
        pass
    return {_SHARED_COUNT_API}(pages, None, consumed)
"""


def test_structure_check_accepts_imported_shared_api_including_alias() -> None:
    direct = _IMPORT_SHARED + _COUNTING_FUNCTION
    assert _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", _COUNTING_FUNCTION, direct
    )
    aliased_function = _COUNTING_FUNCTION.replace(_SHARED_COUNT_API, "count_rows")
    aliased_module = (
        f"from {_SHARED_MODULE} import {_SHARED_COUNT_API} as count_rows, "
        f"{_SHARED_LINE_API}, ConsumedStatementLines\n" + aliased_function
    )
    assert _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", aliased_function, aliased_module
    )
    # The original name is no longer bound once it is imported under an alias.
    assert not _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", _COUNTING_FUNCTION, aliased_module
    )


def test_structure_check_rejects_local_function_shadowing_shared_api() -> None:
    local_def = (
        f"def {_SHARED_COUNT_API}(pages, policy, consumed):\n    return 0\n"
        f"def {_SHARED_LINE_API}(pages):\n    return []\n"
        "class ConsumedStatementLines:\n    pass\n"
    )
    module_source = local_def + _COUNTING_FUNCTION
    assert not _function_calls_api(_COUNTING_FUNCTION, _SHARED_COUNT_API, module_source)
    assert not _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", _COUNTING_FUNCTION, module_source
    )


def test_structure_check_rejects_import_plus_local_redefinition() -> None:
    redefined = _IMPORT_SHARED + f"{_SHARED_COUNT_API} = lambda *a, **k: 0\n"
    assert not _function_calls_api(
        _COUNTING_FUNCTION, _SHARED_COUNT_API, redefined + _COUNTING_FUNCTION
    )
    other_source = f"from some.other import {_SHARED_COUNT_API}\n" + _COUNTING_FUNCTION
    assert not _function_calls_api(_COUNTING_FUNCTION, _SHARED_COUNT_API, other_source)


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_do_not_bypass_shared_unmatched_api(
    filename: str,
    function_name: str,
) -> None:
    path = _BANKS_DIR / filename
    source = _function_source(path, function_name)
    assert not _extractor_bypasses_shared_unmatched_api(source, path.read_text())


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
