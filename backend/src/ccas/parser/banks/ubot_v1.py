"""Union Bank of Taiwan (UBOT) v1 credit card statement parser.

Uses pdfplumber to parse statement PDFs, extracting billing summary
and transaction details. Supports Western date format (YYYY/MM/DD)
with ROC calendar fallback.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date
from functools import partial
from typing import TYPE_CHECKING

from ccas.parser.base import BankParser, ParseError
from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    DueDateValue,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    amount,
    billing_period,
    first_value,
    parse_statement,
    roc_date,
    select_consistent_statement_row,
    western_date,
)
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_mmdd_loose,
    parse_slash_date,
    to_ad_year,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    UBOT_CASHBACK_KEYWORDS,
    is_refund_row,
    parse_amount_cell,
)
from ccas.parser.registry import registry
from ccas.parser.result import StatementBalance, TransactionItem
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
    extract_transactions_table,
    parse_integer_amount,
)
from ccas.parser.unmatched_transaction_rows import (
    ConsumedStatementLines,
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
# Newer UBOT PDFs (e.g. 113/11 onwards) drop the "聯邦銀行" header from page 0
# but retain the "聯邦...卡" card-product naming and the "為您XX月份之信用卡"
# opening line, so identification matches any of these signatures.
_UBOT_KEYWORDS_LEGACY = ("聯邦銀行", "信用卡")
_UBOT_KEYWORDS_REAL = ("為您", "月份之信用卡")

# -- Summary extraction patterns --

# Due date: 繳費截止日：2026/04/15 or 繳款截止日：2026-04-15
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# Total amount: 本期應繳總額：NT$ 12,345
# Exact "本期應繳總額" tier: matched before the looser fallback so a stray
# 「本期最低應繳金額」 cannot be picked up when both appear.
_RE_TOTAL_AMOUNT_EXACT = re.compile(r"本期應繳總額[：:]?\s*(?:NT\$?\s*)?([\d,]+)")
# Looser fallback for layout variants. ``(?<!最低)`` rejects the substring
# 「應繳金額」 inside 「本期最低應繳金額」 (mirrors cathay_v1's guard) so the
# minimum-due figure is never mistaken for the total payable.
_RE_TOTAL_AMOUNT = re.compile(
    r"(?<!最低)(?:本期)?應繳[總金][額額][：:]?\s*(?:NT\$?\s*)?([\d,]+)"
)
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_RE_STATEMENT_PREVIOUS = re.compile(
    rf"^[ \t]*上期金額[ \t]+(?P<amount>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_STATEMENT_PAYMENT = re.compile(
    rf"^[ \t]*上期付款金額已收到[^\r\n]*?"
    rf"(?<![\d/])(?P<amount>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)

# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)

# -- Real PDF anchors (unlabeled grid layout) --

# "以下為您01月份之信用卡消費帳單" — billing month from 為您XX月份 marker
_RE_UBOT_MONTH_REAL = re.compile(r"為您(\d{1,2})月份")
# Rate-row year anchor; closing-date extraction validates its line context below.
_RE_UBOT_CLOSE_DATE = re.compile(r"(?<!\d)(\d{2,3})/(\d{1,2})/\d{1,2}\s+[\d.]+\s*%")
# Due date anchored by auto-debit label: "115/02/11 已申請自動轉帳"
_RE_UBOT_DUE_REAL = re.compile(r"(\d{2,3})/(\d{1,2})/(\d{1,2})\s+已申請自動轉帳")
# The real-layout closing date is the date at the start of the line directly
# after the auto-debit due-date line, followed by its rate on the same line.
_RE_UBOT_CLOSING_DATE_REAL = re.compile(
    r"^[ \t]*\d{2,3}/\d{1,2}/\d{1,2}[ \t]+已申請自動轉帳[ \t]*\r?\n"
    r"[ \t]*(?P<closing_date>\d{2,3}/\d{1,2}/\d{1,2})[ \t]+"
    r"\d+(?:\.\d+)?[ \t]*%[ \t]*起[ \t]*$",
    re.MULTILINE,
)
# Amounts row: "6,850 6,850 4,000,000 優惠注意事項" — first column = 本期應繳總額
_RE_UBOT_TOTAL_REAL = re.compile(
    r"^(?P<total>[\d,]+)(?P<separator_1>\s+)(?P<min_payment>[\d,]+)"
    r"(?P<separator_2>\s+)[\d,]+(?P<separator_3>\s+)優惠",
    re.MULTILINE,
)
# Card header: "聯邦Ｍ悠遊鈦商卡 －正卡 8000"
_RE_UBOT_CARD_HEADER = re.compile(r"聯邦[^\n]*?卡\s*－正卡\s*(\d{3,4})")
# Real transaction line: "12/30 12/26 merchant ... -?amount"; tolerates
# optional leading "+" mobile payment marker and trailing FX/country/currency.
_RE_UBOT_TXN_REAL = re.compile(
    r"^\+?\s*"
    r"(\d{1,2}/\d{1,2})\s+"  # trans_date (MM/DD)
    r"(\d{1,2}/\d{1,2})\s+"  # posting_date (MM/DD)
    r"(.+?)\s+"  # merchant (non-greedy)
    r"(-?[\d,]+)\s*$",  # NT amount at EOL (signed)
    re.MULTILINE,
)
_RE_UBOT_DATED_ROW_PREFIX = re.compile(
    r"^(?:\+\s*)?\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\b"
)
_UBOT_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_UBOT_DATED_ROW_PREFIX,
    ignorable_line=lambda line: _RE_UBOT_CARD_HEADER.match(line) is not None,
)

# -- Transaction patterns --

_RE_TRANSACTION_LINE = re.compile(
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # posting_date
    r"(.+?)\s+"  # merchant
    r"([\d,]+)\s*$",  # amount
    re.MULTILINE,
)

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
    amount_parser=parse_integer_amount,
    refund_predicate=partial(is_refund_row, keywords=UBOT_CASHBACK_KEYWORDS),
    table_refund_uses_amount_text=True,
    full_text_pattern=_RE_TRANSACTION_LINE,
    simple_text_pattern=_RE_TRANSACTION_LINE_SIMPLE,
    table_date_warning="Skipping row with unparseable trans_date: %s",
    table_short_warning="Skipping row with insufficient columns: %s",
    table_unparseable_warning="Skipping unparseable transaction row: %s",
    text_unparseable_warning="Skipping unparseable transaction line: %s",
)


def _ubot_real_due_date(source: SummarySource) -> date | None:
    match = _RE_UBOT_DUE_REAL.search(source.full_text)
    if match is None:
        return None
    return date(
        to_ad_year(int(match.group(1))),
        int(match.group(2)),
        int(match.group(3)),
    )


_UBOT_DUE_DATE_EXTRACTORS = (
    _ubot_real_due_date,
    western_date(_RE_DUE_DATE),
    roc_date(_RE_ROC_DUE_DATE),
)


def _ubot_billing_month(source: SummarySource) -> str | None:
    text = source.full_text
    month_match = _RE_UBOT_MONTH_REAL.search(text)
    close_match = _RE_UBOT_CLOSE_DATE.search(text)
    if month_match and close_match:
        month = int(month_match.group(1))
        year = to_ad_year(int(close_match.group(1)))
        return f"{year}-{month:02d}"

    match = RE_BILLING_MONTH.search(text)
    if match:
        return f"{match.group(1)}-{int(match.group(2)):02d}"
    match = RE_ROC_BILLING_MONTH.search(text)
    if match:
        year = int(match.group(1)) + _ROC_OFFSET
        return f"{year}-{int(match.group(2)):02d}"

    if close_match:
        year = to_ad_year(int(close_match.group(1)))
        month = int(close_match.group(2))
        logger.warning(
            "UBOT 帳單缺月份 marker，退化以利率列推導帳單月份：%d-%02d",
            year,
            month,
        )
        return f"{year}-{month:02d}"

    if month_match:
        due_date = first_value(_UBOT_DUE_DATE_EXTRACTORS, source)
        if isinstance(due_date, DueDateValue):
            due_date = due_date.value
        if due_date is not None:
            month = int(month_match.group(1))
            billing_year = due_date.year - int(month > due_date.month)
            return f"{billing_year}-{month:02d}"
    return None


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    previous_rows = tuple(
        (parse_amount_cell(match.group("amount")),)
        for match in _RE_STATEMENT_PREVIOUS.finditer(text)
    )
    if not previous_rows:
        logger.warning("UBOT %s 找不到摘要列", billing_month)
        return None
    previous_values = select_consistent_statement_row(
        previous_rows, "UBOT", billing_month
    )
    if previous_values is None:
        return None
    previous = previous_values[0]
    received = 0
    for line in text.splitlines():
        if "上期付款金額已收到" not in line:
            continue
        match = _RE_STATEMENT_PAYMENT.fullmatch(line)
        if match is None:
            logger.warning("UBOT %s 上期付款金額已收到列無法解析金額", billing_month)
            return None
        received += abs(parse_amount_cell(match.group("amount")))
    return StatementBalance(
        carried_balance=previous - received,
        new_charges=None,
    )


_UBOT_ZERO_BALANCE_MARKER = "無需繳款"
_UBOT_ZERO_BALANCE_SKIP_REASON = "UBOT 無需繳款零結帳單，略過"


def _ubot_zero_balance_evidence(
    source: SummarySource,
    transactions: Sequence[TransactionItem],
    skipped_foreign: int,
) -> ZeroBalanceEvidence | None:
    if _UBOT_ZERO_BALANCE_MARKER not in source.full_text:
        return None
    total_amount = first_value(_SUMMARY_LAYOUT.total_amount_extractors, source)
    if total_amount is None:
        return None
    return ZeroBalanceEvidence(
        currency_amounts_due=(("TWD", total_amount),),
        transaction_count=len(transactions),
        skipped_foreign_consumer_count=skipped_foreign,
        all_currency_amounts_due_established=False,
        zero_balance_marker_present=True,
    )


def _ubot_raise_if_zero_balance(
    source: SummarySource,
    transactions: Sequence[TransactionItem],
    skipped_foreign: int,
) -> None:
    evidence = _ubot_zero_balance_evidence(source, transactions, skipped_foreign)
    if evidence is not None:
        raise_if_zero_balance_statement(
            evidence, skip_reason=_UBOT_ZERO_BALANCE_SKIP_REASON
        )


def _extract_closing_date(text: str) -> date | None:
    """Extract the date immediately following the real UBOT due-date row."""
    match = _RE_UBOT_CLOSING_DATE_REAL.search(text)
    if match is None:
        return None
    raw_date = match.group("closing_date")
    roc_year = int(raw_date.split("/")[0])
    if not 50 <= roc_year < 200:
        return None
    return parse_slash_date(raw_date, billing_year=0)


def _extract_min_payment(text: str) -> int | None:
    """Extract UBOT's unlabelled minimum payment from the page-1 header row."""
    match = _RE_UBOT_TOTAL_REAL.search(text)
    if match is None:
        return None

    separators = (
        match.group("separator_1"),
        match.group("separator_2"),
        match.group("separator_3"),
    )
    if any(not all(char in " \t" for char in separator) for separator in separators):
        return None

    total_amount = int(match.group("total").replace(",", ""))
    min_payment = int(match.group("min_payment").replace(",", ""))
    if min_payment > total_amount:
        logger.debug("UBOT header-row minimum payment ignored because it exceeds total")
        return None
    return min_payment


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(ctx.statement.full_text),
    closing_date=lambda ctx: _extract_closing_date(ctx.statement.full_text),
    billing_month_extractors=(_ubot_billing_month,),
    due_date_extractors=_UBOT_DUE_DATE_EXTRACTORS,
    total_amount_extractors=(
        amount(_RE_UBOT_TOTAL_REAL, amount_group="total"),
        amount(_RE_TOTAL_AMOUNT_EXACT),
        amount(_RE_TOTAL_AMOUNT),
    ),
)


class UbotV1Parser(BankParser):
    """Union Bank of Taiwan credit card statement v1 parser."""

    bank_code = "UBOT"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if PDF is a UBOT credit card statement.

        Scans all pages because newer UBOT layouts may omit the legacy header.
        """
        try:
            if not pages:
                return False
            text = "\n".join(page.text() for page in pages)
            return self._identify(text)
        except Exception:
            logger.debug(
                "Cannot read statement pages: %s", pages.source_name, exc_info=True
            )
            return False

    def parse(self, pages: StatementPages) -> ParseResult:
        source = SummarySource.from_pages(pages)
        try:
            result = parse_statement(
                self.bank_code,
                source,
                _SUMMARY_LAYOUT,
                lambda year, month, closing: self._extract_transactions(
                    pages, year, month
                ),
            )
        except ParseError as exc:
            if "找不到繳費截止日" not in exc.message:
                raise
            billing_month = first_value(
                _SUMMARY_LAYOUT.billing_month_extractors, source
            )
            total_amount = first_value(_SUMMARY_LAYOUT.total_amount_extractors, source)
            if billing_month is None or total_amount is None:
                raise
            year, month = billing_period(billing_month)
            extracted = self._extract_transactions(pages, year, month)
            _ubot_raise_if_zero_balance(source, extracted.rows, 0)
            raise
        _ubot_raise_if_zero_balance(source, result.transactions, 0)
        return result

    def _identify(self, text: str) -> bool:
        """Check if the joined statement text contains UBOT markers.

        Matches either the legacy bank-name + ``信用卡`` signature or the
        real-PDF ``為您XX月份之信用卡`` opening line used on newer layouts.
        """
        if all(kw in text for kw in _UBOT_KEYWORDS_LEGACY):
            return True
        return all(kw in text for kw in _UBOT_KEYWORDS_REAL)

    def _extract_transactions(
        self,
        pages: Sequence[StatementPage],
        billing_year: int,
        billing_month_num: int = 0,
    ) -> ExtractedTransactionRows:
        """Extract transaction items from all pages.

        Tries table extraction first, then text line parsing.
        """
        items = extract_transactions_table(
            pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
        )
        if items:
            return ExtractedTransactionRows.from_rows(items)

        items, unmatched = _extract_transactions_real(
            pages, billing_year, billing_month_num
        )
        if items:
            return ExtractedTransactionRows.from_rows(
                items, unmatched_row_count=unmatched
            )

        return ExtractedTransactionRows.from_rows(
            extract_legacy_text_transactions(
                pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
            )
        )


# -- Real UBOT text extraction (unlabeled grid layout) --


def _extract_transactions_real(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int = 0,
) -> tuple[list[TransactionItem], int]:
    """Extract transactions from real UBOT PDF text format.

    Processes each page line by line so we can track the currently-active
    card (``聯邦...卡 －正卡 NNNN`` header) and attach it to following
    transaction rows. Uses :data:`_RE_UBOT_TXN_REAL` which tolerates
    leading ``+`` (mobile payment), FX trailers, country codes and
    negative amounts.
    """
    items: list[TransactionItem] = []
    consumed = ConsumedStatementLines()
    for page_index, page in enumerate(pages):
        text = page.text() or ""
        current_card: str | None = None
        for line_index, raw_line in enumerate(text.split("\n")):
            line = raw_line.rstrip()
            if not line:
                continue

            card_match = _RE_UBOT_CARD_HEADER.match(line)
            if card_match:
                current_card = card_match.group(1)
                continue

            match = _RE_UBOT_TXN_REAL.match(line)
            if match is None:
                continue
            consumed.consume(page_index, line_index)

            item = _parse_ubot_real_transaction(
                match, billing_year, billing_month_num, current_card
            )
            if item is not None:
                items.append(item)
    unmatched = count_unmatched_transaction_lines(
        pages, _UBOT_UNMATCHED_ROW_POLICY, consumed
    )
    return items, unmatched


def _parse_ubot_real_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int,
    card_last4: str | None,
) -> TransactionItem | None:
    """Build a TransactionItem from a real-format UBOT regex match."""
    try:
        trans_date = parse_mmdd_loose(match.group(1), billing_year, billing_month_num)
        posting_date = parse_mmdd_loose(match.group(2), billing_year, billing_month_num)
        merchant = match.group(3).strip()
        amount = int(match.group(4).replace(",", ""))
    except (ValueError, IndexError):
        logger.warning("Skipping unparseable UBOT transaction line: %s", match.group(0))
        return None

    if trans_date is None:
        return None

    # 回饋 / 退款 / 沖銷：保留為負數明細（利於對帳），而非整筆丟棄（R26）。
    if is_refund_row(match.group(0), merchant, amount, keywords=UBOT_CASHBACK_KEYWORDS):
        amount = -abs(amount)

    return TransactionItem(
        trans_date=trans_date,
        merchant=merchant,
        amount=amount,
        posting_date=posting_date,
        card_last4=card_last4,
    )


# Module-level registration
registry.register(UbotV1Parser())
