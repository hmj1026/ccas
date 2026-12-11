from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.bill_summary import (
    BillSummary,
    DueDateValue,
    SummaryLayout,
    SummarySource,
    amount,
    extract_bill_summary,
    roc_billing_month,
    roc_date,
    western_billing_month,
    western_date,
)


def _none(source: SummarySource) -> None:
    return None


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


def test_precheck_runs_before_required_fields() -> None:
    calls: list[str] = []

    def precheck(source: SummarySource) -> None:
        calls.append("precheck")

    def month(source: SummarySource) -> str:
        calls.append("month")
        return "2026-03"

    layout = SummaryLayout(
        billing_month_extractors=(month,),
        due_date_extractors=(lambda source: date(2026, 4, 15),),
        total_amount_extractors=(lambda source: 1,),
        before_extract=precheck,
    )
    extract_bill_summary(SummarySource(""), layout)
    assert calls == ["precheck", "month"]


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
        billing_month_extractors=(lambda source: "2026-03",),
        due_date_extractors=(lambda source: date(2026, 4, 15),),
        total_amount_extractors=(lambda source: 1,),
    )
    field_name = {
        "billing_month": "billing_month_extractors",
        "due_date": "due_date_extractors",
        "total_amount": "total_amount_extractors",
    }[missing]
    layout = replace(layout, **{field_name: (_none,)})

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
        ("billing_month_extractors", "找不到帳單月份"),
        ("due_date_extractors", "找不到繳費截止日"),
        ("total_amount_extractors", "找不到應繳總額"),
    ],
)
def test_each_bank_layout_uses_the_shared_missing_field_error(
    bank_module: str, missing_field: str, expected_reason: str
) -> None:
    import importlib

    module = importlib.import_module(bank_module)
    layout = cast(SummaryLayout, module._SUMMARY_LAYOUT)
    overrides: dict[str, object] = {missing_field: (_none,)}
    if missing_field != "billing_month_extractors":
        overrides["billing_month_extractors"] = (lambda source: "2026-03",)
    if missing_field == "total_amount_extractors":
        overrides["due_date_extractors"] = (lambda source: date(2026, 4, 15),)
    layout = replace(layout, **overrides)

    with pytest.raises(ParseError) as exc_info:
        extract_bill_summary(SummarySource(""), layout)
    assert str(exc_info.value) == f"[Parse] 帳單摘要缺失: {expected_reason}"
    assert exc_info.value.context == {}
