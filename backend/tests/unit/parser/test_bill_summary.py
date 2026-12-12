from __future__ import annotations

import re
from datetime import date

import pytest

from ccas.parser.base import DueDateNotFoundError, ParseError
from ccas.parser.bill_summary import (
    BillSummary,
    DueDateValue,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    amount,
    extract_bill_summary,
    first_value,
    parse_statement,
    roc_billing_month,
    roc_date,
    western_billing_month,
    western_date,
)
from ccas.parser.result import TransactionItem


def test_extract_bill_summary_tries_extractors_in_order_and_uses_first_match() -> None:
    calls: list[str] = []

    def month_none(source: SummarySource) -> str | None:
        calls.append("month-none")
        return None

    def month_first(source: SummarySource) -> str | None:
        calls.append("month-first")
        return "2026-03"

    def month_ignored(source: SummarySource) -> str | None:
        calls.append("month-ignored")
        return "2026-04"

    def due(source: SummarySource) -> DueDateValue:
        calls.append("due")
        return DueDateValue(date(2026, 4, 15), estimated=True)

    def total(source: SummarySource) -> int:
        calls.append("total")
        return 1234

    summary = extract_bill_summary(
        SummarySource(""),
        SummaryLayout(
            billing_month_extractors=(month_none, month_first, month_ignored),
            due_date_extractors=(due,),
            total_amount_extractors=(total,),
        ),
    )

    assert summary == BillSummary(
        billing_month="2026-03",
        total_amount=1234,
        due_date=date(2026, 4, 15),
        due_date_estimated=True,
    )
    assert calls == ["month-none", "month-first", "due", "total"]


def test_common_regex_extractors_parse_western_and_roc_values() -> None:
    source = SummarySource("帳單月份：2026年03月 截止日：2026/04/15 金額：NT$ 12,345")
    assert western_billing_month(re.compile(r"(\d{4})年(\d{1,2})月"))(source) == (
        "2026-03"
    )
    assert western_date(re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"))(source) == (
        date(2026, 4, 15)
    )
    assert amount(re.compile(r"金額：NT\$ ([\d,]+)"))(source) == 12345

    roc_source = SummarySource("帳單月份 115年3月 繳款截止日 115/04/15")
    assert roc_billing_month(re.compile(r"(\d{2,3})年(\d{1,2})月"))(roc_source) == (
        "2026-03"
    )
    roc_due = roc_date(re.compile(r"(\d{2,3})/(\d{1,2})/(\d{1,2})"))
    assert roc_due(roc_source) == date(2026, 4, 15)
    assert roc_due(SummarySource("200/04/15")) is None


def test_roc_billing_month_guard_is_opt_in_and_roc_date_accepts_custom_groups() -> None:
    month_pattern = re.compile(r"(\d{2,3})年(\d{1,2})月")
    source = SummarySource("200年04月")
    assert roc_billing_month(month_pattern)(source) == "2111-04"
    assert roc_billing_month(month_pattern, guard=True)(source) is None

    fubon_date = SummarySource("繳款截止日\n113/03/10 115/04/15")
    custom_roc_date = roc_date(
        re.compile(r"繳款截止日\n(\d{3})/(\d{2})/(\d{2})\s+(\d{3})/(\d{2})/(\d{2})"),
        year_group=4,
        month_group=5,
        day_group=6,
    )
    assert custom_roc_date(fubon_date) == date(2026, 4, 15)


def test_regex_extractors_only_read_full_text() -> None:
    source = SummarySource(
        full_text="",
        first_page_text="2026年03月",
        last_page_text="2026/04/15 1,234",
    )
    assert western_billing_month(re.compile(r"(\d{4})年(\d{1,2})月"))(source) is None
    assert western_date(re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"))(source) is None
    assert amount(re.compile(r"([\d,]+)"))(source) is None


def test_first_value_returns_the_first_non_none_result() -> None:
    calls: list[str] = []

    def empty(source: SummarySource) -> None:
        calls.append("empty")
        return None

    def found(source: SummarySource) -> int:
        calls.append("found")
        return 42

    def ignored(source: SummarySource) -> int:
        calls.append("ignored")
        return 99

    assert first_value((empty, found, ignored), SummarySource("")) == 42
    assert calls == ["empty", "found"]


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("billing_month", "找不到帳單月份"),
        ("due_date", "找不到繳費截止日"),
        ("total_amount", "找不到應繳總額"),
    ],
)
def test_missing_required_field_raises_consistent_parse_error(
    missing: str, reason: str
) -> None:
    layout = SummaryLayout(
        billing_month_extractors=(
            () if missing == "billing_month" else (lambda source: "2026-03",)
        ),
        due_date_extractors=(
            () if missing == "due_date" else (lambda source: date(2026, 4, 15),)
        ),
        total_amount_extractors=(
            () if missing == "total_amount" else (lambda source: 1,)
        ),
    )

    with pytest.raises(ParseError) as exc_info:
        extract_bill_summary(SummarySource(""), layout)
    assert str(exc_info.value) == f"[Parse] 帳單摘要缺失: {reason}"
    assert exc_info.value.context == {}


@pytest.mark.parametrize(
    "bank_module",
    [
        "ccas.parser.banks.cathay_v1",
        "ccas.parser.banks.ctbc_v1",
        "ccas.parser.banks.esun_v1",
        "ccas.parser.banks.fubon_v1",
        "ccas.parser.banks.sinopac_v1",
        "ccas.parser.banks.taishin_v1",
        "ccas.parser.banks.ubot_v1",
    ],
)
@pytest.mark.parametrize(
    ("missing_field", "expected_reason"),
    [
        ("billing_month", "找不到帳單月份"),
        ("due_date", "找不到繳費截止日"),
        ("total_amount", "找不到應繳總額"),
    ],
)
def test_each_bank_layout_uses_the_shared_missing_field_error(
    bank_module: str, missing_field: str, expected_reason: str
) -> None:
    import importlib

    module = importlib.import_module(bank_module)
    layout = module._SUMMARY_LAYOUT
    summary_lines = {
        "billing_month": "帳單月份：2026年03月",
        "due_date": "繳費截止日：2026/04/15",
        "total_amount": "本期應繳總額：NT$ 1,234",
    }
    source_text = "\n".join(
        line for field, line in summary_lines.items() if field != missing_field
    )

    with pytest.raises(ParseError) as exc_info:
        extract_bill_summary(
            SummarySource(source_text, source_text, source_text), layout
        )
    assert str(exc_info.value) == f"[Parse] 帳單摘要缺失: {expected_reason}"
    assert exc_info.value.context == {}


def test_ctbc_page_one_due_date_fallback_sets_estimated_through_shared_flow() -> None:
    import importlib

    module = importlib.import_module("ccas.parser.banks.ctbc_v1")
    layout = module._SUMMARY_LAYOUT
    first_page_text = "115 03 1 / 3\n115/03 7.7\n2,967 7.7%"

    estimated = extract_bill_summary(
        SummarySource(first_page_text, first_page_text, ""), layout
    )
    assert estimated.due_date == date(2026, 3, 28)
    assert estimated.due_date_estimated is True

    payment_slip_text = "$2,967 115 03\n$1,000 115/03/28"
    payment_slip_summary = extract_bill_summary(
        SummarySource(
            f"{first_page_text}\n{payment_slip_text}",
            first_page_text,
            payment_slip_text,
        ),
        layout,
    )
    assert payment_slip_summary.due_date == date(2026, 3, 28)
    assert payment_slip_summary.due_date_estimated is False


@pytest.mark.parametrize(
    "missing", ["summary_layout", "row_layout", "transaction_logger", "text_fallback"]
)
def test_table_statement_parser_requires_layout_at_definition(missing: str) -> None:
    from ccas.parser.banks.cathay_v1 import CathayV1Parser
    from ccas.parser.bill_summary import TableStatementParser

    declarations = {
        name: vars(CathayV1Parser)[name]
        for name in (
            "summary_layout",
            "row_layout",
            "transaction_logger",
            "text_fallback",
        )
        if name != missing
    }
    with pytest.raises(TypeError, match=missing):
        type("IncompleteParser", (TableStatementParser,), declarations)


def _no_due_layout(*, total: int, notice: bool) -> SummaryLayout:
    return SummaryLayout(
        billing_month_extractors=(lambda source: "2026-03",),
        due_date_extractors=(),
        total_amount_extractors=(lambda source: total,),
        no_payment_due=lambda source: notice,
    )


def test_missing_due_date_raises_the_typed_error() -> None:
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        extract_bill_summary(SummarySource(""), _no_due_layout(total=0, notice=False))


@pytest.mark.parametrize("total", [0, -50])
def test_bank_notice_with_nothing_owed_yields_summary_without_due_date(
    total: int,
) -> None:
    summary = extract_bill_summary(
        SummarySource(""), _no_due_layout(total=total, notice=True)
    )

    assert summary.due_date is None
    assert summary.no_payment_due is True
    assert summary.total_amount == total


def test_bank_notice_with_amount_owed_still_requires_due_date() -> None:
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        extract_bill_summary(SummarySource(""), _no_due_layout(total=1, notice=True))


def test_statement_without_due_date_needs_at_least_one_transaction() -> None:
    def no_rows(
        year: int, month: int, closing: date | None
    ) -> ExtractedTransactionRows:
        return ExtractedTransactionRows.from_rows(())

    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        parse_statement(
            "TEST", SummarySource(""), _no_due_layout(total=0, notice=True), no_rows
        )


def test_statement_without_due_date_and_with_transaction_is_a_bill() -> None:
    row = TransactionItem(trans_date=date(2026, 3, 2), merchant="測試商店", amount=80)

    def one_row(
        year: int, month: int, closing: date | None
    ) -> ExtractedTransactionRows:
        return ExtractedTransactionRows.from_rows((row,))

    result = parse_statement(
        "TEST", SummarySource(""), _no_due_layout(total=0, notice=True), one_row
    )

    assert result.due_date is None
    assert result.no_payment_due is True
    assert result.transactions == (row,)
