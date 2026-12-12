"""台北富邦銀行 (Taipei Fubon Bank) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date

from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    TableStatementParser,
    amount,
    roc_billing_month,
    roc_date,
    select_consistent_statement_row,
    western_billing_month,
    western_date,
)
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_labelled_closing_date,
    parse_slash_date,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import StatementBalance, TransactionItem
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
)
from ccas.parser.unmatched_transaction_rows import (
    ConsumedStatementLines,
    UnmatchedRowPolicy,
    count_unmatched_transaction_lines,
    iter_statement_page_lines,
)
from ccas.shared.payment_rows import TransactionKind, classify_transaction

logger = logging.getLogger(__name__)

# -- Identification patterns --

_FUBON_KEYWORDS = ("台北富邦", "信用卡")

# -- Summary extraction patterns --

# 繳費截止日：2026/04/15 or 繳款截止日：2026-04-15 or 繳款期限 2026/04/15
_RE_DUE_DATE = re.compile(
    r"(?:繳[費款]截止日|繳款期限)[：:]?\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})"
)
# 本期應繳總額：NT$ 12,345 (forces 本期 prefix so 前期應繳總額 cannot win).
# Suffix alternation matches 總金額 / 總額 / 金額 (mirrors esun_v1's literal).
_RE_TOTAL_AMOUNT_REAL = re.compile(
    r"本期應繳(?:總金額|總額|金額)[：:]?\s*(?:NT\$?\s*)?([\d,]+)"
)
# Fallback: 應繳總額 / 應繳金額 without 本期 prefix (older / simplified layouts).
# Negative lookbehind on 前期 stops the bare 應繳總額 inside 前期應繳總額 from
# winning when no 本期 label exists (mirrors cathay_v1's (?<!最低) guard).
_RE_TOTAL_AMOUNT = re.compile(
    r"(?<!前期)(?:本期)?應繳(?:總金額|總額|金額)[：:]?\s*(?:NT\$?\s*)?([\d,]+)"
)

# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"(?:繳[費款]截止日|繳款期限)[：:]?\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)

# Tabular header format (real FUBON PDFs):
# 帳單年月 ... 繳款截止日 ...
# 115/04   ... 115/04/24  ...
_RE_FUBON_BILLING_MONTH = re.compile(r"帳單年月.*\n\s*(\d{2,3})/(\d{1,2})")
_RE_FUBON_DUE_DATE = re.compile(
    r"繳款截止日.*\n"
    r".*?(\d{2,3})/(\d{1,2})/(\d{1,2})\s+"
    r"(\d{2,3})/(\d{1,2})/(\d{1,2})"
)
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_RE_STATEMENT_BALANCE = re.compile(
    r"^[ \t]*前期應繳總額[ \t]*-[ \t]*繳\(退\)金額[^\r\n]*\r?\n"
    rf"[ \t]*(?P<previous>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<paid>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<adjustment>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<new>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<total>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<minimum>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<revolving>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)

# -- Transaction patterns --

# Card header: "MASTER鈦金正卡末４碼5273" or "VISA白金卡末4碼1234"
_RE_CARD_HEADER = re.compile(r"末[４4]碼(\d{4})")

# Installment suffix in merchant: "(01/06期)" or "(1/6期)"
_RE_INSTALLMENT = re.compile(r"\s*\((\d{1,2})/(\d{1,2})期\)\s*$")

# Text line-based transactions:
# MM/DD  MM/DD  MERCHANT  AMOUNT  (full format with posting date)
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

# Real FUBON format: ROC_DATE MERCHANT ROC_DATE [TWD] AMOUNT
_RE_FUBON_TRANSACTION_LINE = re.compile(
    r"(\d{2,3}/\d{1,2}/\d{1,2})\s+"  # trans_date (ROC)
    r"(.+?)\s+"  # merchant
    r"(\d{2,3}/\d{1,2}/\d{1,2})\s+"  # posting_date (ROC)
    r"(?:TWD\s+)?"  # optional currency
    r"([+-]?[\d,]+)\s*$",  # signed amount
    re.MULTILINE,
)
_RE_FUBON_DATED_ROW_PREFIX = re.compile(r"^\d{2,3}/\d{1,2}/\d{1,2}\b")
_FUBON_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(date_led=_RE_FUBON_DATED_ROW_PREFIX)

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


def _extract_closing_date(text: str) -> date | None:
    lines = text.splitlines()
    for header_index, header_line in enumerate(lines[:-1]):
        headers = header_line.split()
        if "帳單結帳日" not in headers:
            continue
        values = lines[header_index + 1].split()
        closing_column = headers.index("帳單結帳日")
        if closing_column >= len(values):
            continue
        labelled_value = f"帳單結帳日 {values[closing_column]}"
        parsed = parse_labelled_closing_date(labelled_value, "帳單結帳日")
        if parsed is not None:
            return parsed
    return None


def _extract_min_payment(text: str, total_amount: int) -> int | None:
    """Extract minimum payment if the 5th summary value matches total_amount."""
    lines = text.splitlines()
    for header_index, header_line in enumerate(lines[:-1]):
        if "前期應繳總額" not in header_line or "最低應繳金額" not in header_line:
            continue
        tokens = lines[header_index + 1].split()
        if len(tokens) < 6:
            continue
        fifth = parse_optional_amount(tokens[4])
        sixth = parse_optional_amount(tokens[5])
        if fifth is None or sixth is None or fifth != total_amount:
            continue
        return sixth
    return None


def _extract_installment(
    merchant: str,
) -> tuple[str, int | None, int | None]:
    """Extract installment info from merchant and return cleaned merchant."""
    match = _RE_INSTALLMENT.search(merchant)
    if not match:
        return merchant, None, None
    cleaned = merchant[: match.start()].strip()
    return cleaned, int(match.group(1)), int(match.group(2))


def _fubon_tabular_billing_month(source: SummarySource) -> str | None:
    match = _RE_FUBON_BILLING_MONTH.search(source.full_text)
    if match is None:
        return None
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    return f"{int(match.group(1)) + _ROC_OFFSET}-{month:02d}"


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    rows = tuple(
        tuple(parse_amount_cell(value) for value in match.groups())
        for match in _RE_STATEMENT_BALANCE.finditer(text)
    )
    if not rows:
        logger.warning("FUBON %s 找不到摘要列", billing_month)
        return None
    values = select_consistent_statement_row(rows, "FUBON", billing_month)
    if values is None:
        return None
    previous, paid, adjustment, new, _total, _minimum, _revolving = values
    return StatementBalance(
        carried_balance=previous - paid,
        new_charges=new - adjustment,
    )


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(
        ctx.statement.full_text, ctx.total_amount
    ),
    closing_date=lambda ctx: _extract_closing_date(ctx.statement.full_text),
    billing_month_extractors=(
        _fubon_tabular_billing_month,
        western_billing_month(RE_BILLING_MONTH),
        roc_billing_month(RE_ROC_BILLING_MONTH),
    ),
    due_date_extractors=(
        western_date(_RE_DUE_DATE),
        roc_date(_RE_ROC_DUE_DATE),
        roc_date(
            _RE_FUBON_DUE_DATE,
            year_group=4,
            month_group=5,
            day_group=6,
        ),
    ),
    total_amount_extractors=(
        amount(_RE_TOTAL_AMOUNT_REAL),
        amount(_RE_TOTAL_AMOUNT),
    ),
)


class FubonV1Parser(TableStatementParser):
    """台北富邦銀行信用卡帳單 v1 parser。"""

    bank_code = "FUBON"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if this is a Taipei Fubon Bank credit card statement.

        Scans the first 2 pages because some FUBON statements omit
        '信用卡' from page 1 (only showing it in the transaction detail
        section on page 2+).
        """
        try:
            if not pages:
                return False
            text = "\n".join(page.text() for page in pages[:2])
            return self._identify(text)
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    summary_layout = _SUMMARY_LAYOUT
    row_layout = _ROW_LAYOUT
    transaction_logger = logger
    text_fallback = staticmethod(
        lambda pages, year, month: _extract_transactions_text(pages, year, month)
    )

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains Taipei Fubon Bank statement markers."""
        return all(kw in text for kw in _FUBON_KEYWORDS)


# -- Table extraction helpers --


# -- Text line extraction helpers --


def _extract_transactions_text(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int = 0,
) -> ExtractedTransactionRows:
    """Extract transactions from text lines.

    Tries FUBON format (date merchant date [TWD] amount) first,
    then full format (date date merchant amount),
    then simple format (date merchant amount).

    Tracks card_last4 from card header lines (e.g. "末４碼5273").
    """
    items: list[TransactionItem] = []
    current_card: str | None = None
    consumed = ConsumedStatementLines()
    line_splitter = str.splitlines
    for line_ctx in iter_statement_page_lines(pages, line_splitter=line_splitter):
        line = line_ctx.text
        page_index = line_ctx.page_index + 1
        line_index = line_ctx.line_index + 1

        card_match = _RE_CARD_HEADER.search(line)
        if card_match:
            current_card = card_match.group(1)
            continue
        txn_match = _RE_FUBON_TRANSACTION_LINE.match(line.strip())
        if txn_match:
            item = _parse_fubon_text_transaction(
                txn_match,
                billing_year,
                billing_month_num,
                card_last4=current_card,
                page_index=page_index,
                line_index=line_index,
            )
            if item is not None:
                consumed.consume(line_ctx.page_index, line_ctx.line_index)
                items.append(item)

    unmatched = count_unmatched_transaction_lines(
        pages,
        _FUBON_UNMATCHED_ROW_POLICY,
        consumed,
        line_splitter=line_splitter,
    )
    if items:
        return ExtractedTransactionRows.from_rows(items, unmatched_row_count=unmatched)
    return ExtractedTransactionRows.from_rows(
        extract_legacy_text_transactions(
            pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
        ),
        unmatched_row_count=None,
    )


def _parse_fubon_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int = 0,
    *,
    card_last4: str | None = None,
    page_index: int,
    line_index: int,
) -> TransactionItem | None:
    """Parse a FUBON-format text transaction: DATE MERCHANT DATE [TWD] AMOUNT."""
    try:
        trans_date = parse_slash_date(match.group(1), billing_year, billing_month_num)
        raw_merchant = match.group(2).strip()
        posting_date = parse_slash_date(match.group(3), billing_year, billing_month_num)
        amount = parse_amount_cell(match.group(4))

        if trans_date is None:
            return None

        merchant, inst_cur, inst_tot = _extract_installment(raw_merchant)

        # 退款商戶（退款/退費/退貨/沖銷…）保留為負數明細，利於對帳。
        is_return_row = merchant.endswith("(退貨)")
        if amount < 0 and not is_refund_merchant(merchant) and not is_return_row:
            if (
                classify_transaction("FUBON", merchant, amount)
                is not TransactionKind.PAYMENT
            ):
                logger.warning(
                    "略過未標示退款的負數列（頁次 %d，行次 %d）",
                    page_index,
                    line_index,
                )
                return None
        if is_refund_merchant(merchant) or is_return_row:
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
            posting_date=posting_date,
            card_last4=card_last4,
            installment_current=inst_cur,
            installment_total=inst_tot,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的交易行: %s", match.group(0))
        return None


# Module-level registration
registry.register(FubonV1Parser())
