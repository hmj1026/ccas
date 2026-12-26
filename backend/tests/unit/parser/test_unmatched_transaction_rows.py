from __future__ import annotations

import ast
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import NamedTuple, cast

import pytest

from ccas.parser.base import BankParser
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
from ccas.parser.unmatched_transaction_rows import (
    StatementLineScanner,
    StatementSpan,
    UnmatchedRowPolicy,
)

from .conftest import (
    CATHAY_FIRST_PAGE_TEXT,
    CTBC_ROC_FIRST_PAGE_TEXT,
    CTBC_ROC_PAYMENT_PAGE_TEXT,
    ESUN_FIRST_PAGE_TEXT,
    FUBON_FIRST_PAGE_TEXT,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    TAISHIN_FIRST_PAGE_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    make_mock_page,
    parse_fixture_result,
)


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
_SCANNER = "StatementLineScanner"
_LINE_ITERATED_EXTRACTORS = frozenset(
    {
        "cathay_v1.py",
        "fubon_v1.py",
        "sinopac_v1.py",
        "taishin_v1.py",
        "ubot_v1.py",
    }
)

_DATED = re.compile(r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\b")
_SHOP = TransactionItem(trans_date=date(2026, 12, 1), merchant="SHOP", amount=100)


def _policy() -> UnmatchedRowPolicy:
    return UnmatchedRowPolicy(date_led=_DATED)


def _pages(*texts: str) -> list[StatementPage]:
    return cast(list[StatementPage], [make_mock_page(text) for text in texts])


def test_scanner_counts_only_unconsumed_date_led_lines() -> None:
    scanner = StatementLineScanner(
        _pages("12/01 12/02 SHOP 100\n12/01 12/02 rogue"), _policy()
    )
    first, second = scanner.lines()
    assert scanner.add(_SHOP, first)
    assert not scanner.add(None, second)
    assert scanner.finish() == ExtractedTransactionRows((_SHOP,), unmatched_row_count=1)


def test_scanner_counts_late_consumption_without_reading_pages_again() -> None:
    page = make_mock_page("12/01 12/02 A\n12/03 12/04 B")
    scanner = StatementLineScanner([page], _policy())
    lines = scanner.lines()
    first = next(lines)
    second = next(lines)
    scanner.add(_SHOP, first)
    assert scanner.finish().unmatched_row_count == 1
    scanner.skip(second, foreign=True)
    assert scanner.finish() == ExtractedTransactionRows(
        (_SHOP,), skipped_foreign_txn_count=1, unmatched_row_count=0
    )
    page.text.assert_called_once_with()


@pytest.mark.parametrize("item", [_SHOP, None])
def test_scanner_counts_related_lines_only_for_a_parsed_transaction(
    item: TransactionItem | None,
) -> None:
    text = "12/01 12/02 A\n12/03 12/04 B\n12/05 12/06 C"
    scanner = StatementLineScanner(_pages(text, text), _policy())
    _, middle, *_ = scanner.lines()
    scanner.add(item, middle, related_lines=[0, 2])
    result = scanner.finish()

    assert result.rows == ((_SHOP,) if item else ())
    assert result.unmatched_row_count == (3 if item else 6)


def test_scanner_yields_non_blank_lines_with_stable_indices() -> None:
    scanner = StatementLineScanner(_pages("a\n\n  \nb", "c"), _policy())
    assert [
        (line.page_index, line.line_index, line.text) for line in scanner.lines()
    ] == [
        (0, 0, "a"),
        (0, 3, "b"),
        (1, 0, "c"),
    ]
    assert scanner.page_lines(0) == ("a", "", "  ", "b")


def test_scanner_counts_over_the_same_transformed_lines_it_iterates() -> None:
    # The transform drops a header line, shifting every line index by one; a
    # count over the raw text would mis-align the consumed coordinates.
    def drop_header(_page_index: int, text: str) -> str:
        return text.split("\n", 1)[1]

    scanner = StatementLineScanner(
        _pages("HEADER\n12/01 12/02 SHOP 100\n12/03 12/04 rogue"),
        _policy(),
        page_text_transform=drop_header,
        line_splitter=str.splitlines,
    )
    for line in scanner.lines():
        if "SHOP" in line.text:
            scanner.add(_SHOP, line)
    assert scanner.page_text(0).startswith("12/01")
    assert scanner.finish().unmatched_row_count == 1


def test_scanner_marks_every_line_of_a_parsed_span() -> None:
    text = "12/01 12/02 A\n12/03 12/04 B\n12/05 12/06 C"
    scanner = StatementLineScanner(_pages(text), _policy())
    start = text.index("12/01")
    end = text.index("B") + 1
    scanner.add(_SHOP, StatementSpan(0, start, end))
    assert scanner.is_consumed(0, 0)
    assert scanner.is_consumed(0, 1)
    assert not scanner.is_consumed(0, 2)
    assert scanner.finish() == ExtractedTransactionRows((_SHOP,), unmatched_row_count=1)


def test_scanner_keeps_span_coordinates_after_crlf() -> None:
    text = "header\r\n12/01 12/02 A\r\n12/03 12/04 B"
    scanner = StatementLineScanner(
        _pages(text), _policy(), line_splitter=str.splitlines
    )
    scanner.skip(StatementSpan(0, text.index("12/01"), text.index("A") + 1))
    assert scanner.finish() == ExtractedTransactionRows((), unmatched_row_count=1)


@pytest.mark.parametrize("separator", ["\n", "\r\n"])
def test_scanner_span_excludes_next_line_at_end_offset(separator: str) -> None:
    text = f"12/01 12/02 A{separator}12/03 12/04 B"
    scanner = StatementLineScanner(
        _pages(text), _policy(), line_splitter=str.splitlines
    )
    scanner.add(_SHOP, StatementSpan(0, 0, text.index("12/03")))
    assert scanner.finish() == ExtractedTransactionRows((_SHOP,), unmatched_row_count=1)


def test_scanner_empty_span_leaves_date_led_lines_unmatched() -> None:
    scanner = StatementLineScanner(_pages("12/01 12/02 A\n12/03 12/04 B"), _policy())
    empty = StatementSpan(0, 0, 0)
    scanner.skip(empty, foreign=True)
    assert not scanner.add(_SHOP, empty)
    assert scanner.finish() == ExtractedTransactionRows((), unmatched_row_count=2)


def test_scanner_skips_ignorable_and_out_of_section_lines() -> None:
    pages = _pages("12/01 12/02 IGNORE\n12/03 12/04 OUT\n")
    policy = UnmatchedRowPolicy(
        date_led=_DATED, ignorable_line=lambda line: "IGNORE" in line
    )
    assert StatementLineScanner(pages, policy).finish().unmatched_row_count == 1
    scanner = StatementLineScanner(
        pages, policy, section_bounds=lambda text: (0, text.index("\n"))
    )
    assert scanner.finish().unmatched_row_count == 0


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


def _parser(bank_code: str) -> BankParser:
    from ccas.parser.banks.cathay_v1 import CathayV1Parser
    from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
    from ccas.parser.banks.esun_v1 import EsunV1Parser
    from ccas.parser.banks.fubon_v1 import FubonV1Parser
    from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
    from ccas.parser.banks.taishin_v1 import TaishinV1Parser
    from ccas.parser.banks.ubot_v1 import UbotV1Parser

    parsers: dict[str, Callable[[], BankParser]] = {
        "CATHAY": CathayV1Parser,
        "CTBC": CtbcV1Parser,
        "ESUN": EsunV1Parser,
        "FUBON": FubonV1Parser,
        "SINOPAC": SinopacV1Parser,
        "TAISHIN": TaishinV1Parser,
        "UBOT": UbotV1Parser,
    }
    return parsers[bank_code]()


_SUMMARY_PAGES: dict[str, tuple[str, ...]] = {
    "CATHAY": (CATHAY_FIRST_PAGE_TEXT,),
    "CTBC": (CTBC_ROC_FIRST_PAGE_TEXT, CTBC_ROC_PAYMENT_PAGE_TEXT),
    "ESUN": (ESUN_FIRST_PAGE_TEXT,),
    "FUBON": (FUBON_FIRST_PAGE_TEXT,),
    "SINOPAC": (SINOPAC_REAL_FIRST_PAGE_TEXT,),
    "TAISHIN": (TAISHIN_FIRST_PAGE_TEXT,),
    "UBOT": (UBOT_REAL_SUMMARY_TEXT,),
}


def _parse_with_rows(bank_code: str, rows_text: str) -> ParseResult:
    pages = [make_mock_page(text) for text in _SUMMARY_PAGES[bank_code]]
    pages.append(make_mock_page(rows_text))
    return parse_fixture_result(_parser(bank_code), pages)


class _UnmatchedCase(NamedTuple):
    good_rows: str
    bad_row: str


# Each bad_row has the bank's transaction-row shape but its parse helper
# rejects it, so only the shared unmatched count can surface it.
_UNMATCHED_CASES: dict[str, _UnmatchedCase] = {
    # month 13/day 45 is not a calendar date
    "UBOT": _UnmatchedCase("12/01 12/02 SHOP 100", "13/45 12/02 SHOP 100"),
    # ROC month 13
    "TAISHIN": _UnmatchedCase(
        "114/03/01 114/03/02 SHOP 100", "114/13/01 114/03/02 SHOP 100"
    ),
    # summary marker 小計 in the merchant field
    "SINOPAC": _UnmatchedCase(
        "12/01 12/02 4300 OK SHOP 100", "12/01 12/02 4300 小計 1,000"
    ),
    # negative amount without a refund merchant is dropped
    "FUBON": _UnmatchedCase(
        "114/03/01 OK 114/03/02 100", "114/03/01 BAD 114/03/02 -100"
    ),
    # 繳款小計 summary marker in the merchant field
    "CATHAY": _UnmatchedCase(
        "03/01 03/02 全聯 -100", "03/01 03/02 商店繳款小計 -1,000"
    ),
    # ROC month 13
    "CTBC": _UnmatchedCase(
        "115/03/01 115/03/02 SHOP 1,000 1234", "115/13/01 115/03/02 SHOP 1,000 1234"
    ),
    # 本期 summary marker in the merchant field
    "ESUN": _UnmatchedCase(
        "消費明細\n03/01 03/02 SHOP TWD 100", "03/01 03/02 本期合計 TWD 100"
    ),
}

_SECTION_END = {"ESUN": "\n本期消費"}


@pytest.mark.parametrize("bank_code", sorted(_UNMATCHED_CASES))
def test_parse_counts_row_shaped_line_its_parse_helper_rejects(bank_code: str) -> None:
    case = _UNMATCHED_CASES[bank_code]
    end = _SECTION_END.get(bank_code, "")
    clean = _parse_with_rows(bank_code, case.good_rows + end)
    with_bad = _parse_with_rows(bank_code, f"{case.good_rows}\n{case.bad_row}{end}")

    assert clean.transactions, f"{bank_code} fixture lost its good row"
    assert clean.transactions == with_bad.transactions
    assert clean.unmatched_row_count is not None
    assert with_bad.unmatched_row_count == clean.unmatched_row_count + 1


@pytest.mark.parametrize(
    ("bank_code", "rows_text", "skipped_line", "expected_skipped_foreign"),
    [
        (
            "ESUN",
            "消費明細\n03/01 03/02 SHOP TWD 100\n{skipped}\n本期消費",
            "03/03 03/04 AMAZON JPY 1,000",
            1,
        ),
        (
            "SINOPAC",
            "日圓\n{skipped}\n臺幣\n03/05 03/06 4300 SHOP 100",
            "03/01 03/02 SHOP JP 1,000",
            1,
        ),
        (
            "CTBC",
            "115/03/01 115/03/02 SHOP 1,000 1234\n{skipped}",
            "115/03/01 115/03/02 消費暨收費摘要表 1,000 1234",
            0,
        ),
    ],
)
def test_parse_does_not_count_deliberately_skipped_rows_as_unmatched(
    bank_code: str,
    rows_text: str,
    skipped_line: str,
    expected_skipped_foreign: int,
) -> None:
    clean = _parse_with_rows(bank_code, rows_text.format(skipped=""))
    skipped = _parse_with_rows(bank_code, rows_text.format(skipped=skipped_line))

    assert skipped.transactions == clean.transactions
    assert skipped.unmatched_row_count == clean.unmatched_row_count
    assert skipped.skipped_foreign_txn_count == expected_skipped_foreign


@pytest.mark.parametrize(
    ("bank_code", "first", "second"),
    [
        (
            "SINOPAC",
            "03/01 03/02 4300 SHOP A 100\n日圓\n03/02 03/03 FOREIGN A 200",
            "03/03 03/04 FOREIGN B 300\n臺幣\n03/04 03/05 4300 SHOP B 400\n"
            "03/05 03/06 4300 小計 500",
        ),
        (
            "ESUN",
            "消費明細\n03/01 03/02 SHOP A TWD 100\n03/02 03/03 FOREIGN A JPY 200",
            "消費明細\n03/03 03/04 FOREIGN B JPY 300\n03/04 03/05 SHOP B TWD 400\n"
            "03/05 03/06 本期合計 TWD 500\n本期消費",
        ),
    ],
)
def test_parse_keeps_transactions_and_counts_skips_across_pages(
    bank_code: str, first: str, second: str
) -> None:
    pages = _pages(*_SUMMARY_PAGES[bank_code], first, second)
    result = parse_fixture_result(_parser(bank_code), pages)

    assert [(t.merchant, t.amount) for t in result.transactions] == [
        ("SHOP A", 100),
        ("SHOP B", 400),
    ]
    assert result.skipped_foreign_txn_count == 2
    assert result.unmatched_row_count == 1


@pytest.mark.parametrize(
    ("bank_code", "legacy_row"),
    [
        ("CATHAY", "2026/03/01 2026/03/02 FULL FORMAT SHOP 100"),
        ("UBOT", "2026/03/01 2026/03/02 LEGACY MERCHANT 100"),
    ],
)
def test_legacy_fallback_leaves_unmatched_not_measured(
    bank_code: str, legacy_row: str
) -> None:
    result = _parse_with_rows(bank_code, legacy_row + "\n")
    assert result.transactions
    assert result.unmatched_row_count is None


def test_ubot_parse_indented_card_header_attaches_card_last4() -> None:
    text = (
        "為您03月份之信用卡\n"
        "繳費截止日：2026/04/18\n"
        "本期應繳總額：NT$ 100\n"
        "  聯邦Ｍ悠遊鈦商卡 －正卡 8000\n"
        "12/30 12/26 SHOP A 100\n"
    )
    result = parse_fixture_result(_parser("UBOT"), [make_mock_page(text)])
    by_merchant = {txn.merchant: txn.card_last4 for txn in result.transactions}
    assert by_merchant.get("SHOP A") == "8000"


def test_esun_parse_counts_only_date_led_lines_inside_the_detail_section() -> None:
    section = "消費明細\n12/01 12/02 SHOP TWD 100\n本期消費\n"
    clean = _parse_with_rows("ESUN", "頁首資訊\n" + section)
    outside = _parse_with_rows("ESUN", "頁首資訊\n12/05 12/06 雜項列\n" + section)
    inside = _parse_with_rows(
        "ESUN",
        "頁首資訊\n" + section.replace("本期消費", "12/05 12/06 雜項列\n本期消費"),
    )

    assert [txn.merchant for txn in clean.transactions] == ["SHOP"]
    assert outside.unmatched_row_count == clean.unmatched_row_count
    assert clean.unmatched_row_count is not None
    assert inside.unmatched_row_count == clean.unmatched_row_count + 1


def test_ubot_parse_resets_card_last4_per_page() -> None:
    page1 = "聯邦Ｍ悠遊鈦商卡 －正卡 8000\n12/30 12/26 SHOP A 100\n"
    page2 = "12/30 12/26 SHOP B 200\n"
    result = parse_fixture_result(
        _parser("UBOT"),
        [
            make_mock_page(UBOT_REAL_SUMMARY_TEXT),
            make_mock_page(page1),
            make_mock_page(page2),
        ],
    )
    by_merchant = {t.merchant: t.card_last4 for t in result.transactions}
    assert by_merchant["SHOP A"] == "8000"
    assert by_merchant["SHOP B"] is None


# -- Structure: real-layout extractors must count through the shared scanner --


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


def _scanner_methods(source: str, module_source: str) -> set[str]:
    """Methods on the imported scanner whose finished result the extractor returns."""
    local_names = _shared_api_local_names(module_source, _SCANNER)
    if any(_module_rebinds_name(module_source, name) for name in local_names):
        return set()
    nodes = list(ast.walk(ast.parse(source)))
    scanners = {
        target.id
        for node in nodes
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id in local_names
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in nodes:
        if (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "finish"
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id in scanners
        ):
            scanner = node.value.func.value.id
            return {
                call.func.attr
                for call in nodes
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == scanner
            }
    return set()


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
    ) and "add" not in _scanner_methods(source, module_source)


def _extractor_satisfies_unmatched_contract(
    filename: str, source: str, module_source: str
) -> bool:
    required = {"add"}
    if filename in _LINE_ITERATED_EXTRACTORS:
        required.add("lines")
    return required <= _scanner_methods(source, module_source)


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
    ), f"{filename}:{function_name} must count unmatched rows via {_SCANNER}"


_IMPORT_SHARED = f"from {_SHARED_MODULE} import {_SCANNER}\n"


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
    scanner = {_SCANNER}(pages, policy)
    for line in scanner.lines():
        scanner.add(parse(line), line)
    return scanner.finish()
"""


@pytest.mark.parametrize("method", ["lines", "add", "finish"])
def test_structure_check_requires_one_shared_scanner(method: str) -> None:
    bad = _COUNTING_FUNCTION.replace(f"scanner.{method}", f"other.{method}")
    assert not _extractor_satisfies_unmatched_contract(
        "ubot_v1.py", bad, _IMPORT_SHARED + bad
    )


def test_structure_check_accepts_imported_shared_api_including_alias() -> None:
    direct = _IMPORT_SHARED + _COUNTING_FUNCTION
    assert _extractor_satisfies_unmatched_contract(
        "ubot_v1.py", _COUNTING_FUNCTION, direct
    )
    aliased_function = _COUNTING_FUNCTION.replace(_SCANNER, "Scanner")
    aliased_module = (
        f"from {_SHARED_MODULE} import {_SCANNER} as Scanner\n" + aliased_function
    )
    assert _extractor_satisfies_unmatched_contract(
        "ubot_v1.py", aliased_function, aliased_module
    )
    # The original name is no longer bound once it is imported under an alias.
    assert not _extractor_satisfies_unmatched_contract(
        "ubot_v1.py", _COUNTING_FUNCTION, aliased_module
    )


def test_structure_check_rejects_local_class_shadowing_shared_scanner() -> None:
    module_source = f"class {_SCANNER}:\n    pass\n" + _COUNTING_FUNCTION
    assert not _scanner_methods(_COUNTING_FUNCTION, module_source)
    assert not _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", _COUNTING_FUNCTION, module_source
    )


def test_structure_check_rejects_import_plus_local_redefinition() -> None:
    redefined = _IMPORT_SHARED + f"{_SCANNER} = lambda *a, **k: None\n"
    assert not _scanner_methods(_COUNTING_FUNCTION, redefined + _COUNTING_FUNCTION)
    other_source = f"from some.other import {_SCANNER}\n" + _COUNTING_FUNCTION
    assert not _scanner_methods(_COUNTING_FUNCTION, other_source)


def test_structure_check_requires_line_iteration_for_line_based_extractors() -> None:
    no_lines = _COUNTING_FUNCTION.replace("scanner.lines()", "[]")
    module_source = _IMPORT_SHARED + no_lines
    assert not _extractor_satisfies_unmatched_contract(
        "ubot_v1.py", no_lines, module_source
    )
    assert _extractor_satisfies_unmatched_contract(
        "ctbc_v1.py", no_lines, module_source
    )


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
