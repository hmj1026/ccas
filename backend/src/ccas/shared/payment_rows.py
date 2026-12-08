"""Recognition and SQL filtering for statement payment rows.

Payment rows settle a previous statement. They remain transactions for lists and
reconciliation, while spending and parse-quality sums can exclude them using the
same exact bank/merchant/negative-amount table.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from sqlalchemy import and_, func, not_, or_
from sqlalchemy.sql.elements import ColumnElement

PAYMENT_ROW_MERCHANTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "CATHAY": "本行自動扣繳",
        "ESUN": "感謝您辦理本行自動轉帳繳款！",
        "TAISHIN": "您的付款已收到，謝謝您！",
        "SINOPAC": "永豐自扣已入帳，謝謝！",
    }
)

# SQLite's TRIM(X, Y) removes any leading/trailing characters found in Y. Keep
# this set aligned with str.strip() so Python assessment and SQL filters agree.
_SURROUNDING_WHITESPACE = (
    " \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def is_payment_row(bank_code: str, merchant: str, amount: int) -> bool:
    """Return whether the exact bank, trimmed merchant, and negative amount match."""
    expected_merchant = PAYMENT_ROW_MERCHANTS.get(bank_code)
    return (
        expected_merchant is not None
        and amount < 0
        and merchant.strip() == expected_merchant
    )


def exclude_payment_rows_condition(
    bank_code: Any,
    merchant: Any,
    amount: Any,
) -> ColumnElement[bool]:
    """Build a SQL condition that keeps every row except recognized payments."""
    normalized_merchant = func.trim(merchant, _SURROUNDING_WHITESPACE)
    payment_matches = [
        and_(
            bank_code == code,
            normalized_merchant == expected_merchant,
            amount < 0,
        )
        for code, expected_merchant in PAYMENT_ROW_MERCHANTS.items()
    ]
    return not_(or_(*payment_matches))
