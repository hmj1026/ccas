"""跨行共用的退款 / 貸方明細偵測工具。

退款 / 回饋 / 沖銷等貸方明細在 CCAS 全系統保留為負數金額（非整筆丟棄），
利於後續對帳。各家 parser 共用此模組以避免邏輯漂移。

注意「退款」與「繳款」是不同概念：
- 退款（退款 / 退費 / 退貨 / 沖銷）= 商家退錢，保留為負數明細。
- 繳款（自動扣繳 / 付款已收到 / 自扣已入帳）= 持卡人繳清前期帳款；四種已知繳款列
  集中由 ``ccas.shared.payment_rows`` 辨識，與退款分類分開處理。
"""

from __future__ import annotations

import re

# 跨行通用退款商戶關鍵字（保守集合，只收各行皆適用的明確退款措辭）。
# 銀行專屬措辭（如永豐「永豐自扣」）由各 parser 以 ``extra_keywords`` 補充，
# 不放入共用集合，以免把其他行的正常消費誤判為退款。
GENERAL_REFUND_KEYWORDS: tuple[str, ...] = (
    "退款",
    "退費",
    "退貨",
    "沖銷",
    "取消授權",
)

# 明確標示貸方的行首符號（半形/全形負號、(-)）。
REFUND_LINE_PREFIXES: tuple[str, ...] = ("(-)", "－", "(−)")

# 永豐自扣是永豐帳單專屬的自動扣款措辭；UBOT 額外使用回饋／折抵詞彙。
SINOPAC_EXTRA_REFUND_KEYWORDS: tuple[str, ...] = ("永豐自扣",)
UBOT_CASHBACK_KEYWORDS: tuple[str, ...] = (
    "現金回饋",
    "回饋入帳",
    "紅利折抵",
    "抵扣",
    "退款",
    "退貨",
    "退費",
    "沖銷",
)

_AMOUNT_DIGITS = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_OPTIONAL_AMOUNT_PATTERN = re.compile(
    rf"^(?:[+-－−]?{_AMOUNT_DIGITS}|[（(]{_AMOUNT_DIGITS}[）)])$"
)


def is_refund_merchant(merchant: str, *, extra_keywords: tuple[str, ...] = ()) -> bool:
    """Return True if the merchant name marks a refund / credit row.

    Uses ``startswith`` (not substring) so legitimate merchants that merely
    contain a keyword mid-word — e.g. 「退休俱樂部」 — are not mis-flagged.
    Banks may pass ``extra_keywords`` for their own credit wording.
    """
    stripped = merchant.lstrip()
    if not stripped:
        return False
    return stripped.startswith(GENERAL_REFUND_KEYWORDS + extra_keywords)


def is_refund_row(
    raw_line: str,
    merchant: str,
    amount: int,
    *,
    extra_keywords: tuple[str, ...] = (),
    keywords: tuple[str, ...] | None = None,
) -> bool:
    """Return whether a source row is a refund or another credit row.

    ``keywords`` replaces the general merchant set for banks such as UBOT that
    own a complete ordered vocabulary; ``extra_keywords`` extends the shared
    merchant vocabulary for banks such as SinoPac.
    """
    stripped = merchant.lstrip()
    if keywords is None:
        is_credit_merchant = is_refund_merchant(merchant, extra_keywords=extra_keywords)
    else:
        is_credit_merchant = bool(stripped) and stripped.startswith(keywords)
    if is_credit_merchant or amount < 0:
        return True
    return raw_line.lstrip().startswith(REFUND_LINE_PREFIXES)


def parse_amount_cell(raw: str) -> int:
    """Parse an NTD amount cell into a signed integer.

    Handles the three refund encodings real bills use, without raising on
    otherwise-valid numeric input:

    - ``"-500"`` / ``"－500"`` → ``-500``
    - ``"(500)"`` / ``"（500）"`` → ``-500`` (accounting parentheses = credit)
    - ``"500"`` → ``500``

    Commas and surrounding whitespace are stripped. Raises ``ValueError`` for
    genuinely non-numeric input so callers keep their existing ``try/except``
    (which logs and skips the row).
    """
    text = raw.strip().replace(",", "")
    negative = False
    if (text.startswith("(") and text.endswith(")")) or (
        text.startswith("（") and text.endswith("）")
    ):
        negative = True
        text = text[1:-1].strip()
    if text[:1] in ("-", "－", "−"):
        negative = True
        text = text[1:].strip()
    value = int(text)
    return -value if negative else value


def parse_optional_amount(raw: str) -> int | None:
    """Parse a summary amount without allowing malformed text to fail a parse."""
    value = raw.strip()
    if not _OPTIONAL_AMOUNT_PATTERN.fullmatch(value):
        return None
    try:
        return parse_amount_cell(value)
    except (TypeError, ValueError):
        return None
