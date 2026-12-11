"""Shared extraction flow for a bank statement's required summary fields."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from re import Pattern
from typing import Literal

from ccas.parser.base import ParseError
from ccas.parser.dates import ROC_OFFSET
from ccas.parser.pages import StatementPage


@dataclass(frozen=True)
class BillSummary:
    billing_month: str
    total_amount: int
    due_date: date
    due_date_estimated: bool = False
    min_payment: int | None = None
    closing_date: date | None = None


@dataclass(frozen=True)
class DueDateValue:
    value: date
    estimated: bool = False


@dataclass(frozen=True)
class SummarySource:
    full_text: str
    first_page_text: str = ""
    last_page_text: str = ""

    @classmethod
    def from_pages(cls, pages: Sequence[StatementPage]) -> SummarySource:
        page_texts = tuple(page.text() for page in pages)
        return cls(
            full_text="\n".join(page_texts),
            first_page_text=page_texts[0] if page_texts else "",
            last_page_text=page_texts[-1] if page_texts else "",
        )


type BillingMonthExtractor = Callable[[SummarySource], str | None]
type DueDateExtractor = Callable[[SummarySource], date | DueDateValue | None]
type AmountExtractor = Callable[[SummarySource], int | None]
type SummaryHook = Callable[[SummarySource], None]


@dataclass(frozen=True)
class SummaryLayout:
    billing_month_extractors: tuple[BillingMonthExtractor, ...]
    due_date_extractors: tuple[DueDateExtractor, ...]
    total_amount_extractors: tuple[AmountExtractor, ...]
    before_extract: SummaryHook | None = None


type TextScope = Literal["full_text", "first_page_text", "last_page_text"]
type Group = str | int


def _text(source: SummarySource, scope: TextScope) -> str:
    if scope == "full_text":
        return source.full_text
    if scope == "first_page_text":
        return source.first_page_text
    if scope == "last_page_text":
        return source.last_page_text
    raise ValueError(f"Unknown summary text scope: {scope}")


def western_billing_month(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    text_scope: TextScope = "full_text",
) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(_text(source, text_scope))
        if match is None:
            return None
        return f"{match.group(year_group)}-{int(match.group(month_group)):02d}"

    return extract


def roc_billing_month(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    text_scope: TextScope = "full_text",
) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(_text(source, text_scope))
        if match is None:
            return None
        year = int(match.group(year_group)) + ROC_OFFSET
        return f"{year}-{int(match.group(month_group)):02d}"

    return extract


def western_date(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    day_group: Group = 3,
    text_scope: TextScope = "full_text",
) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(_text(source, text_scope))
        if match is None:
            return None
        return date(
            int(match.group(year_group)),
            int(match.group(month_group)),
            int(match.group(day_group)),
        )

    return extract


def roc_date(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    day_group: Group = 3,
    text_scope: TextScope = "full_text",
) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(_text(source, text_scope))
        if match is None:
            return None
        year = int(match.group(year_group))
        if year >= 200:
            return None
        return date(
            year + ROC_OFFSET,
            int(match.group(month_group)),
            int(match.group(day_group)),
        )

    return extract


def amount(
    pattern: Pattern[str],
    *,
    amount_group: Group = 1,
    text_scope: TextScope = "full_text",
) -> AmountExtractor:
    def extract(source: SummarySource) -> int | None:
        match = pattern.search(_text(source, text_scope))
        if match is None:
            return None
        return int(match.group(amount_group).replace(",", ""))

    return extract


def _first_value[T](
    extractors: Sequence[Callable[[SummarySource], T | None]], source: SummarySource
) -> T | None:
    for extractor in extractors:
        value = extractor(source)
        if value is not None:
            return value
    return None


def extract_bill_summary(source: SummarySource, layout: SummaryLayout) -> BillSummary:
    if layout.before_extract is not None:
        layout.before_extract(source)

    billing_month = _first_value(layout.billing_month_extractors, source)
    if billing_month is None:
        raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    due_value = _first_value(layout.due_date_extractors, source)
    if due_value is None:
        raise ParseError("帳單摘要缺失", reason="找不到繳費截止日")
    if isinstance(due_value, DueDateValue):
        due_date = due_value.value
        due_date_estimated = due_value.estimated
    else:
        due_date = due_value
        due_date_estimated = False

    total_amount = _first_value(layout.total_amount_extractors, source)
    if total_amount is None:
        raise ParseError("帳單摘要缺失", reason="找不到應繳總額")

    return BillSummary(
        billing_month=billing_month,
        total_amount=total_amount,
        due_date=due_date,
        due_date_estimated=due_date_estimated,
    )
