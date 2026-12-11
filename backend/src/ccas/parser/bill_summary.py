"""Shared extraction flow for a bank statement's required summary fields."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from re import Pattern

from ccas.parser.base import ParseError
from ccas.parser.dates import ROC_OFFSET
from ccas.parser.pages import StatementPage
from ccas.parser.result import ForeignCurrencyBalance, StatementBalance

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BillSummary:
    billing_month: str
    total_amount: int
    due_date: date
    due_date_estimated: bool = False
    min_payment: int | None = None
    closing_date: date | None = None
    statement_balance: StatementBalance | None = None
    foreign_balances: tuple[ForeignCurrencyBalance, ...] = ()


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


def select_consistent_statement_row(
    rows: Sequence[tuple[int, ...]], bank_code: str, billing_month: str
) -> tuple[int, ...] | None:
    """Select repeated statement rows only when all parsed amounts agree."""
    if not rows:
        return None
    first = rows[0]
    if any(row != first for row in rows[1:]):
        logger.warning(
            "%s %s 摘要列出現 %d 筆，數值不一致",
            bank_code,
            billing_month,
            len(rows),
        )
        return None
    return first


@dataclass(frozen=True)
class SummaryLayout:
    billing_month_extractors: tuple[BillingMonthExtractor, ...]
    due_date_extractors: tuple[DueDateExtractor, ...]
    total_amount_extractors: tuple[AmountExtractor, ...]
    before_extract: SummaryHook | None = None


type Group = str | int


def western_billing_month(pattern: Pattern[str]) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return f"{match.group(1)}-{int(match.group(2)):02d}"

    return extract


def roc_billing_month(
    pattern: Pattern[str],
    *,
    guard: bool = False,
) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        roc_year = int(match.group(1))
        if guard and roc_year >= 200:
            return None
        year = roc_year + ROC_OFFSET
        return f"{year}-{int(match.group(2)):02d}"

    return extract


def western_date(pattern: Pattern[str]) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return date(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )

    return extract


def roc_date(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    day_group: Group = 3,
) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(source.full_text)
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
) -> AmountExtractor:
    def extract(source: SummarySource) -> int | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return int(match.group(amount_group).replace(",", ""))

    return extract


def first_value[T](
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

    billing_month = first_value(layout.billing_month_extractors, source)
    if billing_month is None:
        raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    due_value = first_value(layout.due_date_extractors, source)
    if due_value is None:
        raise ParseError("帳單摘要缺失", reason="找不到繳費截止日")
    if isinstance(due_value, DueDateValue):
        due_date = due_value.value
        due_date_estimated = due_value.estimated
    else:
        due_date = due_value
        due_date_estimated = False

    total_amount = first_value(layout.total_amount_extractors, source)
    if total_amount is None:
        raise ParseError("帳單摘要缺失", reason="找不到應繳總額")

    return BillSummary(
        billing_month=billing_month,
        total_amount=total_amount,
        due_date=due_date,
        due_date_estimated=due_date_estimated,
    )
