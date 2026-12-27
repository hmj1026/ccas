from __future__ import annotations

import importlib
import logging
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
    TransactionLayout,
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
from ccas.parser.transaction_rows import RowLayout

from .conftest import make_statement_pages

_BANK_MODULES = (
    "ccas.parser.banks.cathay_v1",
    "ccas.parser.banks.ctbc_v1",
    "ccas.parser.banks.esun_v1",
    "ccas.parser.banks.fubon_v1",
    "ccas.parser.banks.sinopac_v1",
    "ccas.parser.banks.taishin_v1",
    "ccas.parser.banks.ubot_v1",
)


def test_extract_bill_summary_and_first_value_use_first_match_in_order() -> None:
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

    fv_calls: list[str] = []

    def empty(source: SummarySource) -> None:
        fv_calls.append("empty")
        return None

    def found(source: SummarySource) -> int:
        fv_calls.append("found")
        return 42

    def ignored(source: SummarySource) -> int:
        fv_calls.append("ignored")
        return 99

    assert first_value((empty, found, ignored), SummarySource("")) == 42
    assert fv_calls == ["empty", "found"]


def test_common_regex_extractors_western_roc_and_full_text_scope() -> None:
    source = SummarySource("帳單月份：2026年03月 截止日：2026/04/15 金額：NT$ 12,345")
    assert western_billing_month(re.compile(r"(\d{4})年(\d{1,2})月"))(source) == (
        "2026-03"
    )
    assert western_date(re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"))(source) == (
        date(2026, 4, 15)
    )
    assert amount(re.compile(r"金額：NT\$ ([\d,]+)"))(source) == 12345

    roc_source = SummarySource("帳單月份 115年3月 繳款截止日 115/04/15")
    month_pattern = re.compile(r"(\d{2,3})年(\d{1,2})月")
    assert roc_billing_month(month_pattern)(roc_source) == "2026-03"
    roc_due = roc_date(re.compile(r"(\d{2,3})/(\d{1,2})/(\d{1,2})"))
    assert roc_due(roc_source) == date(2026, 4, 15)
    assert roc_due(SummarySource("200/04/15")) is None

    # Opt-in ROC billing month guard and custom ROC date groups
    out_of_range = SummarySource("200年04月")
    assert roc_billing_month(month_pattern)(out_of_range) == "2111-04"
    assert roc_billing_month(month_pattern, guard=True)(out_of_range) is None

    fubon_date = SummarySource("繳款截止日\n113/03/10 115/04/15")
    custom_roc_date = roc_date(
        re.compile(r"繳款截止日\n(\d{3})/(\d{2})/(\d{2})\s+(\d{3})/(\d{2})/(\d{2})"),
        year_group=4,
        month_group=5,
        day_group=6,
    )
    assert custom_roc_date(fubon_date) == date(2026, 4, 15)

    # Regex extractors only read full_text
    empty_full = SummarySource(
        full_text="",
        first_page_text="2026年03月",
        last_page_text="2026/04/15 1,234",
    )
    assert (
        western_billing_month(re.compile(r"(\d{4})年(\d{1,2})月"))(empty_full) is None
    )
    assert western_date(re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"))(empty_full) is None
    assert amount(re.compile(r"([\d,]+)"))(empty_full) is None


def test_missing_required_field_raises_consistent_parse_error() -> None:
    cases = (
        ("billing_month", "找不到帳單月份"),
        ("due_date", "找不到繳費截止日"),
        ("total_amount", "找不到應繳總額"),
    )
    for missing, reason in cases:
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
        assert str(exc_info.value) == f"[Parse] 帳單摘要缺失: {reason}", missing
        assert exc_info.value.context == {}, missing


def test_each_bank_layout_uses_the_shared_missing_field_error() -> None:
    summary_lines = {
        "billing_month": "帳單月份：2026年03月",
        "due_date": "繳費截止日：2026/04/15",
        "total_amount": "本期應繳總額：NT$ 1,234",
    }
    missing_cases = (
        ("billing_month", "找不到帳單月份"),
        ("due_date", "找不到繳費截止日"),
        ("total_amount", "找不到應繳總額"),
    )
    for bank_module in _BANK_MODULES:
        layout = importlib.import_module(bank_module)._SUMMARY_LAYOUT
        for missing_field, expected_reason in missing_cases:
            source_text = "\n".join(
                line for field, line in summary_lines.items() if field != missing_field
            )
            with pytest.raises(ParseError) as exc_info:
                extract_bill_summary(
                    SummarySource(source_text, source_text, source_text), layout
                )
            assert str(exc_info.value) == f"[Parse] 帳單摘要缺失: {expected_reason}", (
                f"{bank_module}/{missing_field}"
            )
            assert exc_info.value.context == {}, f"{bank_module}/{missing_field}"


def test_ctbc_page_one_due_date_fallback_sets_estimated_through_shared_flow() -> None:
    layout = importlib.import_module("ccas.parser.banks.ctbc_v1")._SUMMARY_LAYOUT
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


def _transactions(*rows: TransactionItem) -> TransactionLayout:
    return TransactionLayout(
        RowLayout(header_requirements=(), row_shapes=()),
        lambda pages, period: ExtractedTransactionRows.from_rows(rows),
        logging.getLogger(__name__),
        legacy=False,
    )


def _no_due_layout(*, total: int, notice: bool) -> SummaryLayout:
    return SummaryLayout(
        billing_month_extractors=(lambda source: "2026-03",),
        due_date_extractors=(),
        total_amount_extractors=(lambda source: total,),
        no_payment_due=lambda source: notice,
    )


def test_missing_due_date_without_valid_notice_raises_typed_error() -> None:
    for total, notice in ((0, False), (1, True)):
        with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
            extract_bill_summary(
                SummarySource(""), _no_due_layout(total=total, notice=notice)
            )


def test_bank_notice_with_nothing_owed_yields_summary_without_due_date() -> None:
    for total in (0, -50):
        summary = extract_bill_summary(
            SummarySource(""), _no_due_layout(total=total, notice=True)
        )
        assert summary.due_date is None, f"total={total}"
        assert summary.no_payment_due is True, f"total={total}"
        assert summary.total_amount == total, f"total={total}"


def test_parse_statement_without_due_date_requires_at_least_one_transaction() -> None:
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        parse_statement(
            "TEST",
            make_statement_pages(),
            _no_due_layout(total=0, notice=True),
            _transactions(),
        )

    row = TransactionItem(trans_date=date(2026, 3, 2), merchant="測試商店", amount=80)
    result = parse_statement(
        "TEST",
        make_statement_pages(),
        _no_due_layout(total=0, notice=True),
        _transactions(row),
    )
    assert result.due_date is None
    assert result.no_payment_due is True
    assert result.transactions == (row,)
