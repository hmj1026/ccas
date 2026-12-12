"""中國信託 (CTBC) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援兩種格式：
- 標籤式（合成測試 PDF）：中文標籤 + 西元年 + 表格式交易
- 民國年式（真實帳單 PDF）：ROC 年 + 文字行式交易
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageOps

from ccas.parser.banks.ctbc.merchant_bitmap import (
    has_trailing_latin_run,
    resolve_dashes,
    trim_extra_trailing_latin,
)
from ccas.parser.banks.ctbc.ocr_postprocess import normalize_ocr_merchant
from ccas.parser.base import BankParser
from ccas.parser.bill_summary import (
    DueDateValue,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    parse_statement,
    select_consistent_statement_row,
)
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_labelled_closing_date,
    parse_slash_date,
)
from ccas.parser.ocr import (
    extract_boxes_from_image,
    extract_text_from_image,
    is_ocr_available,
)
from ccas.parser.pages import StatementPage, StatementPages, image_mask_bitmap
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import (
    QualityFinding,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.transaction_rows import (
    UNREADABLE_MERCHANT_PLACEHOLDER,
    RowLayout,
    TableRowColumns,
    extract_transactions_table,
)
from ccas.parser.unmatched_transaction_rows import (
    ConsumedStatementLines,
    UnmatchedRowPolicy,
    count_unmatched_transaction_lines,
)

if TYPE_CHECKING:
    from ccas.parser.result import ParseResult

logger = logging.getLogger(__name__)

# -- Identification patterns --

_CTBC_KEYWORDS = ("中國信託", "信用卡")
_CTBC_URL_MARKER = "ctbc.tw"

# -- Labeled format (synthetic test PDFs) --

_RE_DUE_DATE = re.compile(r"繳費截止日[：:]\s*(\d{4})/(\d{2})/(\d{2})")
_RE_TOTAL_AMOUNT = re.compile(r"本期應繳總額[：:]\s*NT\$\s*([\d,]+)")
_RE_BILLING_MONTH = re.compile(r"帳單月份[：:]\s*(\d{4})年(\d{2})月")

# -- ROC format (real CTBC PDFs) --

_ROC_OFFSET = ROC_OFFSET
_RE_BILLING_LINE_ROC = re.compile(r"^(\d{3})\s+(\d{2})\s+\d+\s*/\s*\d+", re.MULTILINE)
_RE_ROC_DATE = re.compile(r"(\d{3})/(\d{2})/(\d{2})")
_RE_DOLLAR_AMOUNT = re.compile(r"\$\s*([\d,]+)")
_RE_SUMMARY_ROW_CLOSING_DATE = re.compile(
    r"^(?P<date>\d{3}/\d{2}/\d{2})[ \t]+"
    r"(?:\d[\d,]*[ \t]+){5}\+(?P<total>\d[\d,]*)[ \t]*$",
    re.MULTILINE,
)
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_RE_STATEMENT_BALANCE = re.compile(
    r"^[ \t]*\d{3}/\d{2}/\d{2}[ \t]+"
    rf"(?P<previous>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<new>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<interest>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<paid>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"(?P<refund>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]+"
    rf"\+?(?P<total>[+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_PAGE1_MINIMUM_TOTAL_RATE = re.compile(
    r"^\([ \t]*\)[ \t]+(?P<total>\d[\d,]*)[ \t]+[\d.]+%[ \t]*$",
    re.MULTILINE,
)
_RE_PAGE1_MINIMUM_AMOUNT = re.compile(r"^[ \t]*(?P<amount>\d[\d,]*)(?=$|[ \t])")
_RE_LAST_PAGE_MINIMUM_PAIR = re.compile(
    r"\$[ \t]*(?P<total>\d[\d,]*)[ \t]*\([ \t]*\)[ \t]*"
    r"\$[ \t]*(?P<minimum>\d[\d,]*)[ \t]*\([ \t]*\)"
)
_RE_TRANSACTION_LINE_ROC = re.compile(
    r"(?P<trans_date>\d{3}/\d{2}/\d{2})[ \t]+"
    r"(?P<posting_date>\d{3}/\d{2}/\d{2})[ \t]+"
    r"(?:(?P<description>.+?)[ \t]+)??"
    r"(?P<amount>-?[\d,]+)"
    r"(?:[ \t]+(?P<card_last4>\d{4})"
    r"(?:[ \t]+(?P<currency>[A-Z]{2,4})"
    r"(?:[ \t]+[A-Z]{3}(?:[ \t]+-?[\d,]+(?:\.\d+)?)?)?"
    r"(?:[ \t]+[^\n]*)?)?)?"
    r"[ \t]*$",
    re.MULTILINE,
)
_RE_TWO_ROC_DATES_LINE = re.compile(
    r"^[ \t]*\d{3}/\d{2}/\d{2}[ \t]+\d{3}/\d{2}/\d{2}(?=$|[ \t])"
)
_CTBC_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_TWO_ROC_DATES_LINE,
)


# Garbled font detection: PDFs with embedded/non-unicode fonts produce (cid:N) tokens
_RE_CID = re.compile(r"\(cid:\d+\)")

# OCR legacy format (old CTBC PDFs, embedded fonts, 300-dpi OCR text)
_RE_BILLING_MONTH_OCR_LEGACY = re.compile(r"(\d{2,3})年\s*(\d{2})月")
_RE_DUE_DATE_OCR_LEGACY = re.compile(r"繳款截止日\s+(\d{3})/(\d{2})/(\d{2})")
_RE_TOTAL_AMOUNT_OCR_LEGACY = re.compile(r"本期應繳總金額\s+([\d,]+)")

# 2-page zero-balance bill: rate line "NNN/MM RATE" on page 1
_RE_PAGE1_RATE_LINE = re.compile(r"^\d{3}/\d{2}\s+([\d.]+)$", re.MULTILINE)
# ROC year+month only (no day), negative lookahead avoids matching full NNN/MM/DD dates
_RE_ROC_YEAR_MONTH = re.compile(r"\b(\d{3})/(\d{2})\b(?!/)")


def _extract_closing_date(
    text: str, total_amount: int, billing_year: int
) -> date | None:
    """Extract the labelled closing date or a total-checked summary-row date.

    Closing date is optional metadata; absent or mismatched values remain None
    under the #129 contract and do not need a warning log.
    """
    labelled_date = parse_labelled_closing_date(text, "帳單結帳日")
    if labelled_date is not None:
        return labelled_date

    for match in _RE_SUMMARY_ROW_CLOSING_DATE.finditer(text):
        row_total = parse_optional_amount(match.group("total"))
        if row_total != total_amount:
            continue
        closing_date = parse_slash_date(match.group("date"), billing_year)
        if closing_date is not None:
            return closing_date
    return None


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    rows = tuple(
        tuple(parse_amount_cell(value) for value in match.groups())
        for match in _RE_STATEMENT_BALANCE.finditer(text)
    )
    if not rows:
        logger.warning("CTBC %s 找不到摘要列", billing_month)
        return None
    values = select_consistent_statement_row(rows, "CTBC", billing_month)
    if values is None:
        return None
    previous, new, interest, paid, refund_adjustment, _total = values
    return StatementBalance(
        carried_balance=previous - paid,
        new_charges=new - refund_adjustment,
        other_charges=interest,
    )


def _extract_min_payment(
    first_page_text: str, last_page_text: str, total_amount: int
) -> int | None:
    """Extract the page-1 minimum and cross-check the last-page pair if present.

    Minimum payment is optional metadata; absent or inconsistent values remain
    None under the #129 contract and do not need a warning log.
    """
    lines = first_page_text.splitlines()
    for index, line in enumerate(lines[:-1]):
        match = _RE_PAGE1_MINIMUM_TOTAL_RATE.fullmatch(line.strip())
        if match is None:
            continue

        summary_total = parse_optional_amount(match.group("total"))
        if summary_total != total_amount:
            continue

        minimum_line_index = index + 1
        if re.fullmatch(r"\d{3}/\d{2}", lines[minimum_line_index].strip()):
            minimum_line_index += 1
            if minimum_line_index == len(lines):
                return None

        minimum_match = _RE_PAGE1_MINIMUM_AMOUNT.match(lines[minimum_line_index])
        if minimum_match is None:
            return None
        minimum = parse_optional_amount(minimum_match.group("amount"))
        if minimum is None or minimum > total_amount:
            return None

        for pair_match in _RE_LAST_PAGE_MINIMUM_PAIR.finditer(last_page_text):
            pair_total = parse_optional_amount(pair_match.group("total"))
            pair_minimum = parse_optional_amount(pair_match.group("minimum"))
            if pair_total != total_amount or pair_minimum != minimum:
                return None
        return minimum
    return None


def _is_garbled(text: str) -> bool:
    """Return True if text is predominantly CID-encoded garbage.

    More than 5 (cid:N) tokens indicates the PDF uses embedded fonts
    that pdfplumber cannot decode — OCR fallback is needed.
    """
    return len(_RE_CID.findall(text)) > 5


def _ocr_page_full(page: StatementPage) -> str:
    """OCR an entire page for identification / full-text extraction.

    Uses --psm 3 (auto page layout) at 300 dpi to handle older PDFs
    with embedded fonts whose text cannot be decoded by pdfplumber.
    Returns empty string if OCR is unavailable or fails.
    """
    if not is_ocr_available():
        return ""
    try:
        import pytesseract  # noqa: PLC0415

        pil_image = page.to_image(resolution=300).original
        return pytesseract.image_to_string(
            pil_image, lang="chi_tra", config="--psm 3"
        ).strip()
    except (RuntimeError, OSError, AttributeError):
        logger.debug("整頁 OCR 失敗（用於識別）", exc_info=True)
        return ""


# Known non-transaction text that OCR may extract from section headers.
# "帳單分期" intentionally covers all sub-variants (帳單分期入帳, etc.)
_NON_TRANSACTION_MERCHANTS: frozenset[str] = frozenset(
    {
        "消費暨收費摘要表",
        "帳單分期",
    }
)


def _is_non_transaction_merchant(merchant: str) -> bool:
    """Check if merchant text matches a known non-transaction header."""
    return any(keyword in merchant for keyword in _NON_TRANSACTION_MERCHANTS)


def _normalize_merchant_or_placeholder(merchant: str) -> str:
    """Normalize a merchant name and replace blank results with a placeholder."""
    normalized = normalize_ocr_merchant(merchant)
    return normalized if normalized.strip() else UNREADABLE_MERCHANT_PLACEHOLDER


_ROW_LAYOUT = RowLayout(
    header_requirements=(("交易日", "金額"),),
    row_shapes=(
        TableRowColumns(
            5, transaction_date=0, merchant=3, amount=4, posting_date=1, card_last4=2
        ),
    ),
    amount_parser=parse_amount_cell,
    table_date_fallback=False,
    merchant_transform=_normalize_merchant_or_placeholder,
)


def _roc_to_date(roc_year: int, month: int, day: int) -> date:
    """Convert ROC (minguo) date to Python date."""
    return date(roc_year + _ROC_OFFSET, month, day)


class CtbcV1Parser(BankParser):
    """中國信託信用卡帳單 v1 parser。"""

    bank_code = "CTBC"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if PDF is a CTBC credit card statement."""
        try:
            if not pages:
                return False
            page = pages[0]
            text = page.text()
            if self._identify(text):
                return True
            # Fallback: OCR page 1 for PDFs with garbled/embedded font encoding.
            if is_ocr_available():
                return self._identify(_ocr_page_full(page))
            return False
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    def parse(self, pages: StatementPages) -> ParseResult:
        summary_text = "\n".join(page.text() for page in pages)
        first_page_text = pages[0].text()
        last_page_text = pages[-1].text()
        source = SummarySource(summary_text, first_page_text, last_page_text)
        pre_ocr = source
        if _is_garbled(source.full_text):
            logger.info("偵測到亂碼字型，改用 OCR 全頁解析")
            source = SummarySource(
                full_text="\n".join(_ocr_page_full(page) for page in pages),
                first_page_text=_ocr_page_full(pages[0]) if pages else "",
                last_page_text=_ocr_page_full(pages[-1]) if pages else "",
            )
        result = parse_statement(
            self.bank_code,
            source,
            _SUMMARY_LAYOUT,
            lambda year, month, closing: self._extract_transactions(pages, year, month),
            pre_ocr=pre_ocr,
        )
        unreadable_merchant_count = sum(
            item.merchant == UNREADABLE_MERCHANT_PLACEHOLDER
            for item in result.transactions
        )
        if unreadable_merchant_count:
            logger.warning(
                "CTBC transactions have unreadable merchants: "
                "unreadable_count=%d total_transaction_count=%d",
                unreadable_merchant_count,
                len(result.transactions),
            )
        return result

    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        unreadable_merchant_count = sum(
            item.merchant == UNREADABLE_MERCHANT_PLACEHOLDER
            for item in result.transactions
        )
        if not unreadable_merchant_count:
            return ()
        return (
            QualityFinding(
                f"CTBC 有 {unreadable_merchant_count} 筆交易的商家名稱無法辨識",
                blocking=False,
            ),
        )

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains CTBC statement markers.

        Accepts any of:
        - All Chinese keywords (labeled/synthetic PDFs), OR
        - ROC billing month header (real PDFs, all years)

        The ROC header pattern ``NNN MM P / T`` (e.g. ``115 03 1 / 3``)
        is specific to CTBC statements and sufficient for identification.
        Older PDFs (ROC 106-110) lack the ctbc.tw URL present in newer ones.
        """
        has_keywords = all(kw in text for kw in _CTBC_KEYWORDS)
        has_roc_header = _RE_BILLING_LINE_ROC.search(text) is not None
        return has_keywords or has_roc_header

    def _extract_transactions(
        self,
        pages: Sequence[StatementPage],
        billing_year: int,
        billing_month_num: int = 0,
    ) -> ExtractedTransactionRows:
        """Extract transaction items from all pages.

        Tries table extraction first (labeled format), then
        text line parsing (ROC format). Skips malformed rows.

        ``billing_month_num`` (1-12) enables cross-year correction for the
        labeled MM/DD format: a January bill listing December transactions
        must roll the year back by one. ``0`` (default) disables the shift
        for backward compatibility. The ROC path uses full 民國年 dates and
        is unaffected.
        """
        items = extract_transactions_table(
            pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
        )
        if items:
            return ExtractedTransactionRows.from_rows(items)

        items, unmatched = _extract_transactions_roc(pages)
        return ExtractedTransactionRows.from_rows(items, unmatched_row_count=unmatched)


# -- Labeled format helpers (synthetic test PDFs) --


def _extract_billing_month_labeled(text: str) -> str | None:
    """Extract billing month from labeled format: '帳單月份：YYYY年MM月'.

    Args:
        text: Full PDF text from labeled/synthetic test PDFs.

    Returns:
        Billing month string in 'YYYY-MM' format, or None if not found.
    """
    match = _RE_BILLING_MONTH.search(text)
    if not match:
        return None
    return f"{match.group(1)}-{match.group(2)}"


def _extract_due_date_labeled(text: str) -> date | None:
    """Extract due date from labeled format: '繳費截止日：YYYY/MM/DD'.

    Args:
        text: Full PDF text from labeled/synthetic test PDFs.

    Returns:
        Due date as a Python date, or None if not found.
    """
    match = _RE_DUE_DATE.search(text)
    if not match:
        return None
    return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _extract_total_amount_labeled(text: str) -> int | None:
    """Extract total payable amount from labeled format: '本期應繳總額：NT$N,NNN'.

    Args:
        text: Full PDF text from labeled/synthetic test PDFs.

    Returns:
        Total amount as an integer (TWD), or None if not found.
    """
    match = _RE_TOTAL_AMOUNT.search(text)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def _extract_billing_month_roc(first_page_text: str) -> str | None:
    """Extract billing month from first-line ROC format: '115 03 1 / 3'."""
    match = _RE_BILLING_LINE_ROC.search(first_page_text)
    if not match:
        return None
    roc_year = int(match.group(1))
    month = int(match.group(2))
    ad_year = roc_year + _ROC_OFFSET
    return f"{ad_year}-{month:02d}"


def _extract_due_date_roc(text: str, billing_month: str) -> date | None:
    """Extract the due date from ROC date format on the payment-slip page.

    The slip can carry stray ROC dates (e.g. a posting/print date) besides the
    cutoff, so blindly taking the last match is fragile. Candidates are filtered
    to the plausible due-date window — within the billing month through ~mid of
    the following month (CTBC's nominal cutoff is day 28 of the billing month) —
    and the last in-window match is returned. Returns None when no candidate
    fits, so the caller falls back to the page-1 day-28 estimate.
    """
    matches = _RE_ROC_DATE.findall(text)
    if not matches:
        return None
    try:
        billing_year, billing_month_num = (int(p) for p in billing_month.split("-"))
        window_start = date(billing_year, billing_month_num, 1)
    except (ValueError, IndexError):
        # Malformed billing_month — preserve the legacy last-match behaviour.
        roc_year, month, day = matches[-1]
        return _roc_to_date(int(roc_year), int(month), int(day))
    window_end = window_start + timedelta(days=45)
    candidate: date | None = None
    for roc_year, month, day in matches:
        try:
            parsed = _roc_to_date(int(roc_year), int(month), int(day))
        except ValueError:
            continue
        if window_start <= parsed <= window_end:
            candidate = parsed  # keep the last in-window match
    return candidate


def _extract_total_amount_dollar(text: str) -> int | None:
    """Extract total amount from dollar-prefixed format on payment slip page.

    Expects text from the last page where '$AMOUNT' is the total payable.
    """
    match = _RE_DOLLAR_AMOUNT.search(text)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


_RE_PAGE1_AMOUNT_GENERIC = re.compile(r"^(\d[\d,]*)\s+[\d.]+%$", re.MULTILINE)


def _extract_total_amount_page1(first_page_text: str) -> int | None:
    """Extract total_amount from page 1 for zero-balance 2-page bills.

    First tries to find the interest rate on the rate line (e.g. '113/01 7.58')
    and match 'AMOUNT RATE%' specifically.  Falls back to a generic
    'AMOUNT RATE%' line pattern when no rate line exists (newer format).
    Returns 0 for zero-balance months; None if the pattern cannot be found.
    """
    rate_match = _RE_PAGE1_RATE_LINE.search(first_page_text)
    if rate_match:
        rate_str = rate_match.group(1)
        amount_re = re.compile(rf"(\d[\d,]*)\s+{re.escape(rate_str)}%")
        matches = amount_re.findall(first_page_text)
        if matches:
            return int(matches[-1].replace(",", ""))
    # Fallback: match any "NUMBER RATE%" line on page 1 (e.g. "0 15%")
    matches = _RE_PAGE1_AMOUNT_GENERIC.findall(first_page_text)
    if not matches:
        return None
    return int(matches[-1].replace(",", ""))


def _extract_due_date_page1(first_page_text: str) -> tuple[date, bool] | None:
    """Extract due date from page 1 when no payment slip page exists.

    Returns a ``(due_date, estimated)`` pair, or ``None`` if no ROC
    year/month token is present at all.

    Resolution order:
    1. Prefer a complete ROC date (``NNN/MM/DD``) on page 1 — this is the
       statement's exact cutoff and is **not** estimated (``estimated=False``).
    2. Otherwise fall back to year+month only (e.g. '113/01') and estimate the
       cutoff as day 28 per CTBC's nominal due day (``estimated=True``). The
       real cutoff varies by month-end / holiday順延, so an over-estimate can
       push a reminder too late — callers should widen reminder windows when
       this flag is set.
    """
    full_match = _RE_ROC_DATE.search(first_page_text)
    if full_match is not None:
        roc_year, month, day = full_match.groups()
        return _roc_to_date(int(roc_year), int(month), int(day)), False

    matches = _RE_ROC_YEAR_MONTH.findall(first_page_text)
    if not matches:
        return None
    roc_year_str, month_str = matches[-1]
    roc_year = int(roc_year_str)
    month = int(month_str)
    logger.warning(
        "CTBC 無法取得精確繳費截止日，估算為 %d/%02d/28 (ROC)", roc_year, month
    )
    return _roc_to_date(roc_year, month, 28), True


# -- OCR legacy format helpers (old CTBC PDFs with garbled font encoding) --


def _extract_billing_month_ocr_legacy(text: str) -> str | None:
    """Extract billing month from old CTBC OCR text: '103年 09月'."""
    match = _RE_BILLING_MONTH_OCR_LEGACY.search(text)
    if not match:
        return None
    roc_year = int(match.group(1))
    month = int(match.group(2))
    ad_year = roc_year + _ROC_OFFSET
    return f"{ad_year}-{month:02d}"


def _extract_due_date_ocr_legacy(text: str) -> date | None:
    """Extract due date from old CTBC OCR text: '繳款截止日 103/09/28'."""
    match = _RE_DUE_DATE_OCR_LEGACY.search(text)
    if not match:
        return None
    return _roc_to_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _extract_total_amount_ocr_legacy(text: str) -> int | None:
    """Extract total amount from old CTBC OCR text: '本期應繳總金額 133'."""
    match = _RE_TOTAL_AMOUNT_OCR_LEGACY.search(text)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def _ctbc_billing_month(source: SummarySource) -> str | None:
    return (
        _extract_billing_month_roc(source.first_page_text)
        or _extract_billing_month_labeled(source.full_text)
        or _extract_billing_month_ocr_legacy(source.full_text)
    )


def _ctbc_due_date_payment_slip(source: SummarySource) -> date | None:
    if _extract_total_amount_dollar(source.last_page_text) is None:
        return None
    billing_month = _ctbc_billing_month(source)
    if billing_month is None:
        return None
    return _extract_due_date_roc(source.last_page_text, billing_month)


def _ctbc_due_date_page1(source: SummarySource) -> DueDateValue | None:
    result = _extract_due_date_page1(source.first_page_text)
    if result is None:
        return None
    return DueDateValue(value=result[0], estimated=result[1])


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(
        ctx.pre_ocr.first_page_text, ctx.pre_ocr.last_page_text, ctx.total_amount
    ),
    closing_date=lambda ctx: _extract_closing_date(
        ctx.pre_ocr.full_text, ctx.total_amount, ctx.billing_year
    ),
    billing_month_extractors=(_ctbc_billing_month,),
    due_date_extractors=(
        lambda source: _extract_due_date_labeled(source.full_text),
        lambda source: _extract_due_date_ocr_legacy(source.full_text),
        _ctbc_due_date_payment_slip,
        _ctbc_due_date_page1,
    ),
    total_amount_extractors=(
        lambda source: _extract_total_amount_labeled(source.full_text),
        lambda source: _extract_total_amount_ocr_legacy(source.full_text),
        lambda source: _extract_total_amount_dollar(source.last_page_text),
        lambda source: _extract_total_amount_page1(source.first_page_text),
    ),
)


# Merchant image detection thresholds (CTBC PDF layout-specific).
# Merchant name images start at x ~ 125, distinguishable from icons/logos
# by their minimum width.
_MERCHANT_IMG_X0_MIN = 120.0
_MERCHANT_IMG_X0_MAX = 135.0
_MERCHANT_IMG_MIN_WIDTH = 30.0
# White margin added around the embedded bitmap before OCR. Tesseract drops
# glyphs that touch the image edge; the bitmap is cropped tight to the ink.
_BITMAP_OCR_BORDER_PX = 10

# Per-statement cache of merchant readings keyed by bitmap size and pixels, so
# rows printing the same description (byte-identical bitmaps) read the same.
_BitmapReadings = dict[tuple[tuple[int, int], bytes], str]


def _find_merchant_images(
    page: StatementPage,
) -> list[dict[str, Any]]:
    """Find merchant name images in the transaction area.

    CTBC PDFs render merchant names as images at x ~ 125.
    Returns image bounding boxes in stable top-to-bottom order for row matching;
    ``source`` keeps the page's image entry so its bitmap can be decoded.
    """
    return sorted(
        [
            {
                "x0": float(img["x0"]),
                "x1": float(img.get("x1", float(img["x0"]) + float(img["width"]))),
                "width": float(img["width"]),
                "top": img["top"],
                "bottom": img["bottom"],
                "source": img,
            }
            for img in page.images
            if _MERCHANT_IMG_X0_MIN < float(img["x0"]) < _MERCHANT_IMG_X0_MAX
            and float(img["width"]) > _MERCHANT_IMG_MIN_WIDTH
        ],
        key=lambda img: (img["top"], img["x0"]),
    )


def _read_merchant_image(
    page: StatementPage,
    image: dict[str, Any],
    readings: _BitmapReadings,
) -> str:
    """Read a merchant image, preferring its embedded bitmap.

    The page render resamples the bitmap at a different sub-pixel offset on
    every row, so one printed description OCRs as several texts. The bitmap
    itself is identical for every row printing the same description, so it is
    read once per statement: with a white border, then unpadded, and only if
    both are empty from the page render as before. Without a decodable bitmap
    the page render is the only reading.
    """
    bitmap = image_mask_bitmap(image.get("source") or {})
    if bitmap is None or not is_ocr_available():
        return _ocr_merchant_image(page, image)
    key = (bitmap.size, bitmap.tobytes())
    text = readings.get(key)
    if text is None:
        padded = ImageOps.expand(bitmap, border=_BITMAP_OCR_BORDER_PX, fill=255)
        text = ""
        for read_image in (padded, bitmap):
            text = extract_text_from_image(read_image)
            if text:
                text = _correct_from_bitmap(text, bitmap, read_image, image)
                break
        readings[key] = text
    if text:
        return text
    # An empty bitmap reading stays cached so the bitmap is not re-read, but
    # each row then gets its own page-render reading, exactly as before: reusing
    # one row's render for all rows would blank rows whose render is readable.
    logger.info(
        "CTBC merchant bitmap OCR empty, using page render: x=%.0f y=%.0f",
        float(image["x0"]),
        float(image["top"]),
    )
    return _ocr_merchant_image(page, image)


def _correct_from_bitmap(
    text: str,
    bitmap: Image.Image,
    read_image: Image.Image,
    image: dict[str, Any],
) -> str:
    """Apply the corrections that the bitmap itself decides.

    ``read_image`` is the image the text was read from (bordered or not), so
    tesseract's character boxes line up with its pixels.
    """
    dashes = resolve_dashes(text, bitmap)
    if dashes.ambiguous:
        logger.debug(
            "CTBC merchant dash left unresolved: x=%.0f y=%.0f",
            float(image["x0"]),
            float(image["top"]),
        )
    text = dashes.text
    if has_trailing_latin_run(text):
        boxes = extract_boxes_from_image(read_image)
        text = trim_extra_trailing_latin(text, boxes, read_image)
    return text


def _ocr_merchant_image(
    page: StatementPage,
    img_bbox: dict[str, Any],
) -> str:
    """Crop a merchant image region from a 300 dpi page render and OCR it.

    Returns the raw recognized text, or empty string on failure. Merchant-name
    normalization is applied once downstream in ``_parse_roc_transaction`` via
    the unified ``normalize_ocr_merchant`` (single SSOT in ``ocr_postprocess``).
    """
    if not is_ocr_available():
        return ""

    try:
        x0 = float(img_bbox["x0"])
        top = float(img_bbox["top"])
        x1 = float(img_bbox["x1"])
        bottom = float(img_bbox["bottom"])
        cropped = page.crop((x0, top, x1, bottom))
        pil_image = cropped.to_image(resolution=300).original
        return extract_text_from_image(pil_image)
    except (ValueError, AttributeError, OSError):
        logger.warning(
            "商戶圖片 OCR 失敗: x=%.0f y=%.0f",
            img_bbox["x0"],
            img_bbox["top"],
            exc_info=True,
        )
        return ""


def _match_merchant_to_transaction(
    merchant_images: list[dict[str, Any]],
    page: StatementPage,
    transaction_position: dict[str, float] | None,
    used_indices: set[int],
    readings: _BitmapReadings,
) -> str:
    """Assign an unused merchant image overlapping a transaction's y position."""
    if not merchant_images or transaction_position is None:
        return ""

    row_top = float(transaction_position["top"])
    row_bottom = float(transaction_position["bottom"])
    row_center = (row_top + row_bottom) / 2
    candidates: list[tuple[float, int]] = []
    for i, img in enumerate(merchant_images):
        if i in used_indices:
            continue

        image_top = float(img["top"])
        image_bottom = float(img.get("bottom", image_top + float(img.get("height", 0))))
        if min(row_bottom, image_bottom) > max(row_top, image_top):
            image_center = (image_top + image_bottom) / 2
            candidates.append((abs(row_center - image_center), i))

    if candidates:
        _, image_index = min(candidates)
        used_indices.add(image_index)
        return _read_merchant_image(page, merchant_images[image_index], readings)

    return ""


def _description_cell_bbox(
    words: list[dict[str, str | float]],
    match: re.Match[str],
    transaction_position: dict[str, float] | None,
    *,
    page_number: int,
    row_index: int,
) -> dict[str, float] | None:
    """Return the textless merchant-cell crop between the posting date and amount."""
    if transaction_position is None:
        logger.warning(
            "CTBC description-cell geometry unavailable: page=%d row=%d "
            "reason=no_position",
            page_number,
            row_index,
        )
        return None

    row_top = float(transaction_position["top"])
    row_bottom = float(transaction_position["bottom"])
    if row_bottom <= row_top:
        logger.warning(
            "CTBC description-cell geometry unavailable: page=%d row=%d "
            "reason=degenerate_box",
            page_number,
            row_index,
        )
        return None
    row_words = sorted(
        (
            word
            for word in words
            if float(word["bottom"]) > row_top and float(word["top"]) < row_bottom
        ),
        key=lambda word: float(word["x0"]),
    )
    if not row_words:
        logger.warning(
            "CTBC description-cell geometry unavailable: page=%d row=%d "
            "reason=no_row_words",
            page_number,
            row_index,
        )
        return None
    trans_date = match.group("trans_date")
    posting_date = match.group("posting_date")
    amount_text = match.group("amount")
    degenerate_box = False

    for trans_index, trans_word in enumerate(row_words):
        if trans_word["text"] != trans_date:
            continue
        for posting_index in range(trans_index + 1, len(row_words)):
            posting_word = row_words[posting_index]
            if posting_word["text"] != posting_date:
                continue
            amount_word = next(
                (
                    word
                    for word in row_words[posting_index + 1 :]
                    if word["text"] == amount_text
                    and float(word["x0"]) >= float(trans_word["x1"])
                ),
                None,
            )
            if amount_word is None:
                continue
            left = float(posting_word["x1"])
            right = float(amount_word["x0"])
            if right <= left:
                degenerate_box = True
                break
            return {
                "x0": left,
                "top": row_top,
                "x1": right,
                "bottom": row_bottom,
            }
    reason = "degenerate_box" if degenerate_box else "no_row_words"
    logger.warning(
        "CTBC description-cell geometry unavailable: page=%d row=%d reason=%s",
        page_number,
        row_index,
        reason,
    )
    return None


def _scale_description_bbox(
    page: StatementPage,
    page_image: Image.Image,
    bbox: dict[str, float],
) -> tuple[int, int, int, int]:
    """Scale a PDF point box into a clamped pixel box on the rendered page."""
    page_x0, page_top, page_x1, page_bottom = page.bbox
    scale_x = page_image.width / (page_x1 - page_x0)
    scale_y = page_image.height / (page_bottom - page_top)
    left = math.floor((bbox["x0"] - page_x0) * scale_x)
    top = math.floor((bbox["top"] - page_top) * scale_y)
    right = math.ceil((bbox["x1"] - page_x0) * scale_x)
    bottom = math.ceil((bbox["bottom"] - page_top) * scale_y)
    left = max(0, min(page_image.width, left))
    top = max(0, min(page_image.height, top))
    right = max(0, min(page_image.width, right))
    bottom = max(0, min(page_image.height, bottom))
    return left, top, right, bottom


def _ocr_description_cell(
    page_image: Image.Image,
    pixel_bbox: tuple[int, int, int, int],
    *,
    page_number: int,
    row_index: int,
) -> str:
    """OCR a single rendered description line, isolating failure to its row."""
    context = f"page={page_number} row={row_index}"
    try:
        return extract_text_from_image(page_image.crop(pixel_bbox), context=context)
    except Exception as exc:  # noqa: BLE001 -- preserve this transaction on OCR errors
        logger.warning(
            "CTBC description-cell OCR failed: %s error_type=%s",
            context,
            type(exc).__name__,
            exc_info=True,
        )
        return ""


def _extract_transactions_roc(
    pages: Sequence[StatementPage],
) -> tuple[list[TransactionItem], int]:
    """Extract transactions from text lines in ROC date format.

    Pattern: 'YYY/MM/DD YYY/MM/DD [DESCRIPTION] AMOUNT [CARD4 [CURRENCY]]'.
    Merchant names are extracted via OCR from embedded images when
    tesseract is available and inline text is absent; otherwise falls back
    to inline text or a visible placeholder when none is available.
    """
    consumed = ConsumedStatementLines()
    items: list[TransactionItem] = []
    cell_ocr_available = is_ocr_available()
    bitmap_readings: _BitmapReadings = {}
    for page_number, page in enumerate(pages, start=1):
        page_index = page_number - 1
        text = page.text() or ""
        merchant_images = _find_merchant_images(page)
        used_indices: set[int] = set()
        matches = list(_RE_TRANSACTION_LINE_ROC.finditer(text))
        for line_number, line in enumerate(text.splitlines(), start=1):
            if (
                _RE_TWO_ROC_DATES_LINE.match(line)
                and _RE_TRANSACTION_LINE_ROC.search(line) is None
            ):
                logger.warning(
                    "CTBC ROC two-date line did not match transaction pattern: "
                    "page=%d line=%d",
                    page_number,
                    line_number,
                )
        needs_positions = bool(merchant_images) or any(
            cell_ocr_available and not (match.group("description") or "").strip()
            for match in matches
        )
        if needs_positions:
            try:
                transaction_positions = page.search(
                    _RE_TRANSACTION_LINE_ROC,
                    regex=True,
                    return_chars=False,
                    return_groups=False,
                )
            except Exception as exc:  # noqa: BLE001 -- leave rows visible on bad text geometry
                logger.warning(
                    "CTBC transaction row geometry failed: page=%d error_type=%s",
                    page_number,
                    type(exc).__name__,
                )
                transaction_positions = []
        else:
            transaction_positions = []
        page_cell_ocr_enabled = cell_ocr_available
        if len(matches) != len(transaction_positions):
            if merchant_images:
                logger.warning(
                    "CTBC ROC search position count mismatch: "
                    "page=%d, matches=%d, positions=%d",
                    page_number,
                    len(matches),
                    len(transaction_positions),
                )
            # Positions are paired with matches by index; a count mismatch
            # would crop the wrong row, so leave the placeholders in place.
            if cell_ocr_available and any(
                not (match.group("description") or "").strip() for match in matches
            ):
                page_cell_ocr_enabled = False
                logger.warning(
                    "CTBC description-cell OCR skipped, position count mismatch: "
                    "page=%d, matches=%d, positions=%d",
                    page_number,
                    len(matches),
                    len(transaction_positions),
                )

        page_words: list[dict[str, str | float]] | None = None
        page_image: Image.Image | None = None
        unmatched_rows = 0
        for index, match in enumerate(matches):
            transaction_position = (
                transaction_positions[index]
                if index < len(transaction_positions)
                else None
            )
            inline_merchant = (match.group("description") or "").strip()
            # Inline CTBC merchant text takes precedence over an image at the same row.
            if inline_merchant:
                merchant = inline_merchant
                matched_image = False
            else:
                used_count = len(used_indices)
                merchant = _match_merchant_to_transaction(
                    merchant_images,
                    page,
                    transaction_position,
                    used_indices,
                    bitmap_readings,
                )
                if merchant_images and len(used_indices) == used_count:
                    unmatched_rows += 1
                matched_image = len(used_indices) != used_count
            if _is_non_transaction_merchant(merchant) and not (
                merchant.strip().startswith("帳單分期")
            ):
                logger.warning(
                    "跳過非交易行（已知標題）：page=%d row=%d",
                    page_number,
                    index + 1,
                )
                consumed.consume_text_span(page_index, text, *match.span())
                continue
            # Cell-OCR text intentionally skips _is_non_transaction_merchant
            # (image-OCR text above does not): the row count must not change
            # when OCR misreads a description as a header keyword.
            if (
                page_cell_ocr_enabled
                and not inline_merchant
                and not matched_image
                and not merchant.strip()
            ):
                try:
                    if page_words is None:
                        page_words = page.words()
                    description_bbox = _description_cell_bbox(
                        page_words,
                        match,
                        transaction_position,
                        page_number=page_number,
                        row_index=index + 1,
                    )
                except Exception as exc:  # noqa: BLE001 -- keep one bad row isolated
                    logger.warning(
                        "CTBC description-cell geometry failed: page=%d row=%d "
                        "error_type=%s",
                        page_number,
                        index + 1,
                        type(exc).__name__,
                    )
                    description_bbox = None
                if description_bbox is not None:
                    try:
                        if page_image is None:
                            page_image = page.to_image(resolution=300).original
                        pixel_bbox = _scale_description_bbox(
                            page, page_image, description_bbox
                        )
                        merchant = _ocr_description_cell(
                            page_image,
                            pixel_bbox,
                            page_number=page_number,
                            row_index=index + 1,
                        )
                    except Exception as exc:  # noqa: BLE001 -- keep a failed row visible
                        logger.warning(
                            "CTBC description-cell OCR failed: page=%d row=%d "
                            "error_type=%s",
                            page_number,
                            index + 1,
                            type(exc).__name__,
                            exc_info=True,
                        )
            item = _parse_roc_transaction(match, merchant=merchant)
            if item is not None:
                consumed.consume_text_span(page_index, text, *match.span())
                items.append(item)
        unused_images = len(merchant_images) - len(used_indices)
        if merchant_images and (unmatched_rows or unused_images):
            logger.warning(
                "CTBC ROC merchant image matching incomplete: page=%d, "
                "unmatched_rows=%d, unused_images=%d",
                page_number,
                unmatched_rows,
                unused_images,
            )
    unmatched = count_unmatched_transaction_lines(
        pages, _CTBC_UNMATCHED_ROW_POLICY, consumed
    )
    return items, unmatched


def _parse_roc_transaction(
    match: re.Match[str],
    *,
    merchant: str = "",
) -> TransactionItem | None:
    """Parse a single ROC-format transaction line."""
    try:
        raw_trans = match.group("trans_date")
        raw_posting = match.group("posting_date")
        raw_amount = match.group("amount")
        card_last4 = match.group("card_last4")
        # Currency code (TW, US, etc.) is not stored separately.

        ty, tm, td = raw_trans.split("/")
        trans_date = _roc_to_date(int(ty), int(tm), int(td))

        py_, pm, pd = raw_posting.split("/")
        posting_date = _roc_to_date(int(py_), int(pm), int(pd))

        # 退款保留為負數明細（與 refund_policy 一致）。金額本身可能帶負號，
        # 或依 OCR/內嵌商戶名是否為退款措辭判定（-abs 防重複負數化）。
        inline_merchant = (match.group("description") or "").strip()
        merchant_name = _normalize_merchant_or_placeholder(inline_merchant or merchant)
        amount = parse_amount_cell(raw_amount)
        if is_refund_merchant(merchant_name):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant_name,
            amount=amount,
            posting_date=posting_date,
            card_last4=card_last4,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的 ROC 交易行: %s", match.group(0))
        return None


# Module-level registration
registry.register(CtbcV1Parser())
