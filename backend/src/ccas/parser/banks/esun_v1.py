"""玉山銀行 (E.SUN) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from ccas.parser.base import BankParser, DueDateNotFoundError
from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    ExtractedTransactionRows,
    SummaryContext,
    SummaryLayout,
    SummarySource,
    amount,
    billing_period,
    first_value,
    parse_statement,
    roc_billing_month,
    roc_date,
    select_consistent_statement_row,
    western_billing_month,
    western_date,
)
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_full_date_token,
    parse_mmdd_on_or_before,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import (
    ForeignCurrencyBalance,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.skipped_foreign_quality import SkippedForeignTxnQualityMixin
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
    extract_transactions_table,
)
from ccas.parser.unmatched_transaction_rows import (
    ConsumedStatementLines,
    StatementLine,
    UnmatchedRowPolicy,
    count_unmatched_transaction_lines,
)
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    raise_if_zero_balance_statement,
)

if TYPE_CHECKING:
    from ccas.parser.result import ParseResult

logger = logging.getLogger(__name__)

# -- Identification patterns --

# ESUN PDFs may not contain "玉山銀行" on page 0 — only in later pages.
# The distinctive marker is "玉山" + "信用卡帳單" anywhere in the document.
_ESUN_KEYWORDS = ("玉山", "信用卡帳單")

# -- Summary extraction patterns --

# Real ESUN format: 這是您 115年02月 信用卡帳單 (ROC year)
_RE_ESUN_REAL_BILLING = re.compile(
    r"這是您\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*信用卡帳單"
)
# 繳費截止日：2026/04/15 or 繳款截止日：2026-04-15
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# Real ESUN format: "115/04/07 7.88%" or "2026/12/07 7.88%".
# Use percent-rate as anchor to avoid matching unrelated dates, and a year
# boundary so a Gregorian year cannot be partially matched as an ROC year.
_RE_ESUN_REAL_DUE_DATE = re.compile(
    r"(?<!\d)(\d{2,3}|\d{4})/(\d{1,2})/(\d{1,2})\s+\d+\.\d+\s*%"
)
# The 帳單結帳日 label is part of a bitmap (#281); only its value reaches the
# text layer. It opens the page-1 line ending "<cash advance> / <limit> 元",
# e.g. "2026/11/21 12,345 / 123,456 元" or ROC "115/11/21 ...".
_RE_ESUN_CLOSING_DATE = re.compile(
    r"^[ \t]*(?P<date>\d{2,4}/\d{1,2}/\d{1,2})[ \t]+"
    r"[\d,]+[ \t]*/[ \t]*[\d,]+[ \t]*元[ \t]*$",
    re.MULTILINE,
)
# A closing date is accepted only this close before the due date.
_ESUN_MAX_CLOSING_TO_DUE_DAYS = 45
# Prefer "本期應繳總金額： TWD 26,920" on later pages (real format), including
# negative TWD overpayments. The first-pass regex avoids minimum-payment headers.
_RE_TOTAL_AMOUNT_REAL = re.compile(
    r"本期應繳總金額[：:]?\s*(?:NT\$?|TWD)\s*([+\-−]?[\d,]+)"
)
# Summary table fallback: currency, previous balance, new charges, total due,
# minimum payment. The total due is the third amount following the currency.
_RE_TOTAL_AMOUNT_REAL_TABLE = re.compile(
    r"繳款幣別\s+上期未繳餘額\s+本期新增款項\s+本期應繳總金額\s+本期最低應繳金額"
    r"\s+TWD\s+[-−]?[\d,]+\s+[-−]?[\d,]+\s+([+\-−]?[\d,]+)\s+[\d,]+"
)
# Real summary table: minimum payment is the fourth amount after the TWD marker.
_RE_ESUN_MIN_PAYMENT = re.compile(
    r"繳款幣別[ \t]+上期未繳餘額[ \t]+本期新增款項[ \t]+本期應繳總金額"
    r"[ \t]+本期最低應繳金額[ \t]*\r?\n"
    r"[ \t]*TWD[ \t]+[+\-−－]?[\d,]+[ \t]+[+\-−－]?[\d,]+[ \t]+[+\-−－]?[\d,]+"
    r"[ \t]+([+-]?[\d,]+)"
)
_FOREIGN_CURRENCIES = "JPY|USD|EUR|GBP|AUD|CNY|HKD|KRW|SGD|THB|CAD|NZD|CHF"
_SUMMARY_CURRENCIES = f"TWD|{_FOREIGN_CURRENCIES}"
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_DECIMAL_STATEMENT_AMOUNT = rf"{_STATEMENT_AMOUNT}(?:\.[0-9]+)?"
_RE_STATEMENT_BALANCE = re.compile(
    rf"^[ \t]*TWD[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_SUMMARY_CURRENCY_ROW = re.compile(
    rf"^[ \t]*({_SUMMARY_CURRENCIES})"
    rf"[ \t]+([+\-−－]?{_DECIMAL_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_DECIMAL_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_DECIMAL_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_DECIMAL_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
# Fallback: standalone legacy labels only; notice prose is not a bill total.
_RE_TOTAL_AMOUNT = re.compile(
    r"(?m)(?:^[ \t]*|(?<=\u200b))(?:本期)?應繳(?:總金額|總額|金額)"
    r"(?:[：:][ \t]*(?:(?:NT\$?|TWD)[ \t]*)?|[ \t]+(?:NT\$?|TWD)[ \t]+)"
    r"([\d,]+)(?![\d,])(?![ \t]*元)"
)

# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)

# -- Transaction patterns --

# Real ESUN format: MM/DD MM/DD MERCHANT TWD AMOUNT [MARKER]
_RE_ESUN_TXN_LINE = re.compile(
    r"^(\d{1,2}/\d{1,2})\s+(\d{1,2}/\d{1,2})\s+"
    r"(.+?)(?:\s+TWD\s+[\d,]+)?\s+TWD\s+(-?[\d,]+)(?:\s+[A-Z])?\s*$",
    re.MULTILINE,
)
# Single-date refund/payment row (e.g. "03/09 感謝您辦理本行自動轉帳繳款！ TWD -10,615")
_RE_ESUN_TXN_SINGLE_DATE = re.compile(
    r"^(\d{1,2}/\d{1,2})\s+(.+?)\s+TWD\s+(-?[\d,]+)(?:\s+[A-Z])?\s*$",
    re.MULTILINE,
)
# Foreign-currency ESUN transaction row (e.g. dual-currency card JPY section).
# Intentionally skipped (not stored), but counted so we log a warning.
_RE_ESUN_FOREIGN_TXN_LINE = re.compile(
    rf"^\d{{1,2}}/\d{{1,2}}(?:\s+\d{{1,2}}/\d{{1,2}})?\s+"
    rf".+?\s+({_FOREIGN_CURRENCIES})"
    r"\s+-?[\d,]+(?:\.\d+)?(?:\s+[A-Z])?\s*$",
    re.MULTILINE,
)
_RE_ESUN_DATE_LED_LINE = re.compile(
    r"^\d{1,2}/\d{1,2}(?:\s+\d{1,2}/\d{1,2}\b|\s+\S)",
    re.MULTILINE,
)
_ESUN_TXN_SECTION_START_MARKERS = ("消費明細", "帳單明細", "消費日")
_ESUN_TXN_SECTION_END_MARKERS = (
    "本期消費",
    "繳款資訊",
    "貼心提醒",
    "玉山銀行客服",
    "本期應繳",
)

_ESUN_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_ESUN_DATE_LED_LINE,
)


def _esun_transaction_section_bounds(text: str) -> tuple[int, int]:
    """Character bounds of the transaction detail block within one page."""
    start = 0
    for marker in _ESUN_TXN_SECTION_START_MARKERS:
        idx = text.find(marker)
        if idx != -1:
            start = max(start, idx)
    if start == 0:
        date_match = _RE_ESUN_DATE_LED_LINE.search(text)
        if date_match is not None:
            start = date_match.start()
    end = len(text)
    for marker in _ESUN_TXN_SECTION_END_MARKERS:
        idx = text.find(marker, start)
        if idx != -1 and idx < end:
            end = idx
    return start, end


def _page_line_char_bounds(text: str) -> list[tuple[int, int]]:
    bounds: list[tuple[int, int]] = []
    offset = 0
    for line in text.split("\n"):
        bounds.append((offset, offset + len(line)))
        offset += len(line) + 1
    return bounds


# Text line-based transactions:
# YYYY/MM/DD  YYYY/MM/DD  MERCHANT  AMOUNT
_RE_TRANSACTION_LINE = re.compile(
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # posting_date
    r"(.+?)\s+"  # merchant
    r"([\d,]+)\s*$",  # amount
    re.MULTILINE,
)

# Simpler line: date merchant amount (no posting date)
_RE_TRANSACTION_LINE_SIMPLE = re.compile(
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(.+?)\s+"  # merchant
    r"([\d,]+)\s*$",  # amount
    re.MULTILINE,
)

_ROW_LAYOUT = RowLayout(
    header_requirements=(("交易日", "金額"),),
    row_shapes=(
        TableRowColumns(
            5, transaction_date=0, merchant=3, amount=4, posting_date=1, card_last4=2
        ),
        TableRowColumns(3, transaction_date=0, merchant=1, amount=2),
    ),
    amount_parser=parse_amount_cell,
    full_text_pattern=_RE_TRANSACTION_LINE,
    simple_text_pattern=_RE_TRANSACTION_LINE_SIMPLE,
)


def _extract_min_payment(text: str) -> int | None:
    match = _RE_ESUN_MIN_PAYMENT.search(text)
    return parse_optional_amount(match.group(1)) if match else None


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    rows = tuple(
        tuple(parse_amount_cell(value) for value in match.groups())
        for match in _RE_STATEMENT_BALANCE.finditer(text)
    )
    if not rows:
        logger.warning("ESUN %s 找不到摘要列", billing_month)
        return None
    values = select_consistent_statement_row(rows, "ESUN", billing_month)
    if values is None:
        return None
    carried, new, _total, _minimum = values
    return StatementBalance(carried_balance=carried, new_charges=new)


def _esun_real_due_date(source: SummarySource) -> date | None:
    match = _RE_ESUN_REAL_DUE_DATE.search(source.full_text)
    if match is None:
        return None
    year = int(match.group(1))
    if year < 200:
        year += _ROC_OFFSET
    return date(year, int(match.group(2)), int(match.group(3)))


def _esun_closing_date(ctx: SummaryContext) -> date | None:
    """Return the unlabelled page-1 closing date when it precedes the due date."""
    if ctx.due_date is None:
        return None
    match = _RE_ESUN_CLOSING_DATE.search(ctx.statement.first_page_text)
    if match is None:
        return None
    closing_date = parse_full_date_token(match.group("date"))
    if closing_date is None:
        return None
    days_to_due = (ctx.due_date - closing_date).days
    if not 0 < days_to_due <= _ESUN_MAX_CLOSING_TO_DUE_DAYS:
        return None
    return closing_date


def _latest_transaction_date(year: int, month: int, closing_date: date | None) -> date:
    """Return the last day an ``MM/DD`` row of this statement can fall on.

    Billing month M closes late in month M+1 (#286), so without a closing date
    the limit is the end of month M+1.
    """
    if closing_date is not None:
        return closing_date
    logger.info("ESUN %04d-%02d 無結帳日，以帳單月份次月月底補齊交易年份", year, month)
    months = year * 12 + month + 1  # zero-based index of month M+2
    return date(months // 12, months % 12 + 1, 1) - timedelta(days=1)


def _esun_summary_amount(
    pattern: re.Pattern[str],
) -> Callable[[SummarySource], int | None]:
    def extract(source: SummarySource) -> int | None:
        match = pattern.search(source.full_text)
        return parse_optional_amount(match.group(1)) if match is not None else None

    return extract


_ESUN_TOTAL_AMOUNT_EXTRACTORS = (
    _esun_summary_amount(_RE_TOTAL_AMOUNT_REAL),
    _esun_summary_amount(_RE_TOTAL_AMOUNT_REAL_TABLE),
    amount(_RE_TOTAL_AMOUNT),
)


@dataclass(frozen=True)
class EsunSummaryCurrencyRow:
    """One currency row from the E.SUN statement summary table."""

    currency: str
    carried_balance: Decimal
    new_charges: Decimal
    total_due: Decimal
    min_payment: Decimal


def _parse_decimal_cell(raw: str) -> Decimal:
    normalized = raw.strip().replace(",", "").replace("−", "-").replace("－", "-")
    return Decimal(normalized)


def parse_esun_summary_currency_rows(text: str) -> tuple[EsunSummaryCurrencyRow, ...]:
    """Parse consistent currency rows from the E.SUN statement summary table."""
    rows_by_currency: dict[str, list[EsunSummaryCurrencyRow]] = {}
    for match in _RE_SUMMARY_CURRENCY_ROW.finditer(text):
        row = EsunSummaryCurrencyRow(
            currency=match.group(1),
            carried_balance=_parse_decimal_cell(match.group(2)),
            new_charges=_parse_decimal_cell(match.group(3)),
            total_due=_parse_decimal_cell(match.group(4)),
            min_payment=_parse_decimal_cell(match.group(5)),
        )
        rows_by_currency.setdefault(row.currency, []).append(row)

    consistent: list[EsunSummaryCurrencyRow] = []
    for currency, group in rows_by_currency.items():
        first = group[0]
        if any(row != first for row in group[1:]):
            logger.warning(
                "ESUN 摘要列幣別 %s 出現 %d 筆且數值不一致，略過",
                currency,
                len(group),
            )
            continue
        consistent.append(first)
    return tuple(consistent)


_ESUN_ZERO_BALANCE_SKIP_REASON = "ESUN 本期無消費且各幣別應繳皆為 0，略過"


def _esun_zero_balance_evidence(
    full_text: str,
    transactions: Sequence[TransactionItem],
    foreign_txn_count: int,
) -> ZeroBalanceEvidence | None:
    rows = parse_esun_summary_currency_rows(full_text)
    if not rows:
        return None
    return ZeroBalanceEvidence(
        currency_amounts_due=tuple((row.currency, int(row.total_due)) for row in rows),
        transaction_count=len(transactions),
        skipped_foreign_consumer_count=foreign_txn_count,
        all_currency_amounts_due_established=True,
    )


def _enforce_esun_zero_balance(
    *,
    total_amount: int | None,
    full_text: str,
    transactions: Sequence[TransactionItem],
    foreign_txn_count: int,
) -> None:
    if total_amount != 0:
        return
    evidence = _esun_zero_balance_evidence(full_text, transactions, foreign_txn_count)
    if evidence is None:
        return
    raise_if_zero_balance_statement(
        evidence, skip_reason=_ESUN_ZERO_BALANCE_SKIP_REASON
    )


def _count_foreign_txn_lines(pages: Sequence[StatementPage]) -> int:
    skipped_foreign_counts: dict[str, int] = {}
    for page in pages:
        text = page.text() or ""
        for match in _RE_ESUN_FOREIGN_TXN_LINE.finditer(text):
            currency = match.group(1)
            skipped_foreign_counts[currency] = (
                skipped_foreign_counts.get(currency, 0) + 1
            )
    for currency, count in skipped_foreign_counts.items():
        logger.warning("略過外幣 (%s) 交易明細區塊，共 %d 筆", currency, count)
    return sum(skipped_foreign_counts.values())


def _extract_all_transactions(
    pages: StatementPages, latest_date: date
) -> ExtractedTransactionRows:
    transactions = extract_transactions_table(
        pages, latest_date.year, latest_date.month, _ROW_LAYOUT, logger
    )
    if transactions:
        return ExtractedTransactionRows.from_rows(
            transactions,
            skipped_foreign_txn_count=_count_foreign_txn_lines(pages),
        )
    return _extract_transactions_text(pages, latest_date)


def _foreign_balances(text: str) -> tuple[ForeignCurrencyBalance, ...]:
    return tuple(
        ForeignCurrencyBalance(
            currency=row.currency,
            total_amount=row.total_due,
            min_payment=row.min_payment,
        )
        for row in parse_esun_summary_currency_rows(text)
        if row.currency != "TWD"
    )


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(ctx.statement.full_text),
    closing_date=_esun_closing_date,
    foreign_balances=lambda ctx: _foreign_balances(ctx.statement.full_text),
    billing_month_extractors=(
        roc_billing_month(_RE_ESUN_REAL_BILLING, guard=True),
        western_billing_month(RE_BILLING_MONTH),
        roc_billing_month(RE_ROC_BILLING_MONTH),
    ),
    due_date_extractors=(
        western_date(_RE_DUE_DATE),
        roc_date(_RE_ROC_DUE_DATE),
        _esun_real_due_date,
    ),
    total_amount_extractors=_ESUN_TOTAL_AMOUNT_EXTRACTORS,
)


class EsunV1Parser(SkippedForeignTxnQualityMixin, BankParser):
    """玉山銀行信用卡帳單 v1 parser。"""

    bank_code = "ESUN"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if PDF is an E.SUN credit card statement.

        Scans all pages because some ESUN bills only mention "玉山銀行" on
        later pages (e.g. in the account-debit footer on page 3).
        """
        try:
            if not pages:
                return False
            full_text = "\n".join(page.text() for page in pages)
            return self._identify(full_text)
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    def parse(self, pages: StatementPages) -> ParseResult:
        source = SummarySource.from_pages(pages)
        extracted: ExtractedTransactionRows | None = None

        def check_zero_balance(ctx: SummaryContext) -> None:
            if ctx.total_amount != 0:
                return
            nonlocal extracted
            extracted = _extract_all_transactions(
                pages,
                _latest_transaction_date(
                    *billing_period(ctx.billing_month), _esun_closing_date(ctx)
                ),
            )
            _enforce_esun_zero_balance(
                total_amount=ctx.total_amount,
                full_text=ctx.statement.full_text,
                transactions=extracted.rows,
                foreign_txn_count=extracted.skipped_foreign_txn_count,
            )

        try:
            return parse_statement(
                self.bank_code,
                source,
                _SUMMARY_LAYOUT,
                lambda year, month, closing: (
                    extracted
                    or _extract_all_transactions(
                        pages, _latest_transaction_date(year, month, closing)
                    )
                ),
                before_optional_fields=check_zero_balance,
            )
        except DueDateNotFoundError:
            # ESUN prints no 無需繳款 notice, so a missing due date never makes
            # a bill; it is only checked for a 零結帳單 before failing.
            billing_month = first_value(
                _SUMMARY_LAYOUT.billing_month_extractors, source
            )
            total_amount = first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, source)
            if billing_month is None or total_amount != 0:
                raise
            extracted_rows = _extract_all_transactions(
                pages, _latest_transaction_date(*billing_period(billing_month), None)
            )
            _enforce_esun_zero_balance(
                total_amount=total_amount,
                full_text=source.full_text,
                transactions=extracted_rows.rows,
                foreign_txn_count=extracted_rows.skipped_foreign_txn_count,
            )
            raise

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains E.SUN statement markers."""
        return all(kw in text for kw in _ESUN_KEYWORDS)


# -- Table extraction helpers --


# -- Text line extraction helpers --


def _extract_transactions_text(
    pages: Sequence[StatementPage], latest_date: date
) -> ExtractedTransactionRows:
    """Extract transactions from text lines and count skipped foreign rows.

    Tries the real ESUN MM/DD + TWD format first, then falls back to the
    older full-date patterns for synthetic/test fixtures.
    """
    items: list[TransactionItem] = []
    skipped_foreign_counts: dict[str, int] = {}
    consumed = ConsumedStatementLines()
    page_texts = [page.text() or "" for page in pages]
    section_bounds = [_esun_transaction_section_bounds(text) for text in page_texts]
    page_line_bounds = [_page_line_char_bounds(text) for text in page_texts]

    def _esun_line_in_section(line_ctx: StatementLine) -> bool:
        start, end = section_bounds[line_ctx.page_index]
        bounds = page_line_bounds[line_ctx.page_index]
        if line_ctx.line_index >= len(bounds):
            return False
        line_start, line_end = bounds[line_ctx.line_index]
        return line_start >= start and line_end <= end

    for page_index, page in enumerate(pages):
        text = page_texts[page_index]
        page_spans: list[tuple[int, int]] = []
        for match in _RE_ESUN_TXN_LINE.finditer(text):
            item = _parse_esun_real_transaction(match, latest_date)
            if item is not None:
                consumed.consume_text_span(page_index, text, *match.span())
                items.append(item)
                page_spans.append(match.span())
        # Single-date rows (refunds, payments) — skip text already captured
        # by the two-date pattern to avoid double-counting.
        for match in _RE_ESUN_TXN_SINGLE_DATE.finditer(text):
            if any(s <= match.start() < e for s, e in page_spans):
                continue
            item = _parse_esun_single_date_transaction(match, latest_date)
            if item is not None:
                consumed.consume_text_span(page_index, text, *match.span())
                items.append(item)
                page_spans.append(match.span())
        for match in _RE_ESUN_FOREIGN_TXN_LINE.finditer(text):
            if any(s <= match.start() < e for s, e in page_spans):
                continue
            consumed.consume_text_span(page_index, text, *match.span())
            currency = match.group(1)
            skipped_foreign_counts[currency] = (
                skipped_foreign_counts.get(currency, 0) + 1
            )
    for currency, count in skipped_foreign_counts.items():
        logger.warning("略過外幣 (%s) 交易明細區塊，共 %d 筆", currency, count)
    foreign_txn_count = sum(skipped_foreign_counts.values())
    unmatched = count_unmatched_transaction_lines(
        pages,
        _ESUN_UNMATCHED_ROW_POLICY,
        consumed,
        line_in_section=_esun_line_in_section,
    )
    if items:
        return ExtractedTransactionRows.from_rows(
            items,
            skipped_foreign_txn_count=foreign_txn_count,
            unmatched_row_count=unmatched,
        )

    # Legacy text fallback. Full format across all pages first; the simple-format
    # guard must sit OUTSIDE the page loop so a multi-page bill does not skip the
    # fallback on later pages once an earlier page matched full format.
    return ExtractedTransactionRows.from_rows(
        extract_legacy_text_transactions(
            pages, latest_date.year, latest_date.month, _ROW_LAYOUT, logger
        ),
        skipped_foreign_txn_count=foreign_txn_count,
        unmatched_row_count=None,
    )


def _parse_esun_real_transaction(
    match: re.Match[str], latest_date: date
) -> TransactionItem | None:
    """Parse a real-ESUN MM/DD + TWD transaction line."""
    try:
        trans_date = parse_mmdd_on_or_before(match.group(1), latest_date)
        posting_date = parse_mmdd_on_or_before(match.group(2), latest_date)
        merchant = match.group(3).strip()
        amount = parse_amount_cell(match.group(4))

        if trans_date is None:
            logger.warning("跳過日期無法解析的 ESUN 交易行: %s", match.group(0))
            return None

        # Skip rows that are summary/subtotal lines rather than real txns.
        if "本期" in merchant or "上期" in merchant or "合計" in merchant:
            return None

        # 退款商戶（退款/退費/退貨/沖銷…）保留為負數明細，利於對帳。
        if is_refund_merchant(merchant):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
            posting_date=posting_date,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的 ESUN 交易行: %s", match.group(0))
        return None


def _parse_esun_single_date_transaction(
    match: re.Match[str], latest_date: date
) -> TransactionItem | None:
    """Parse a single-date ESUN refund/payment line."""
    try:
        trans_date = parse_mmdd_on_or_before(match.group(1), latest_date)
        merchant = match.group(2).strip()
        amount = parse_amount_cell(match.group(3))

        if trans_date is None:
            logger.warning("跳過日期無法解析的 ESUN 單日期交易行: %s", match.group(0))
            return None

        # Skip summary rows: "上期應繳金額： TWD 10,615" etc.
        if "應繳" in merchant or "合計" in merchant:
            return None

        # 退款/沖銷等貸方明細保留為負數明細。
        if is_refund_merchant(merchant):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的 ESUN 單日期交易行: %s", match.group(0))
        return None


# Module-level registration
registry.register(EsunV1Parser())
