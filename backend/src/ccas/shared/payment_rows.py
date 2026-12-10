"""Recognition and SQL filtering for statement payment rows.

Payment rows settle a previous statement. They remain transactions for lists and
reconciliation, while spending and parse-quality sums can exclude them using the
same exact bank/merchant/negative-amount table.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from sqlalchemy import and_, func, not_, or_
from sqlalchemy.sql.elements import ColumnElement


@dataclass(frozen=True)
class PaymentRowRule:
    """Per-bank rules for rows that are balance movements rather than spending."""

    exact: tuple[str, ...] = ()
    negative_suffixes: tuple[str, ...] = ()
    negative_prefixes: tuple[str, ...] = ()
    positive_globs: tuple[tuple[str, re.Pattern[str]], ...] = ()


_CATHAY_INSTALLMENT_PRINCIPAL_GLOB = "帳單分期 [0-9][0-9]/[0-9][0-9]"
_CATHAY_INSTALLMENT_PRINCIPAL_RE = re.compile(r"帳單分期 [0-9]{2}/[0-9]{2}")
_CTBC_INSTALLMENT_PRINCIPAL_EXACT_GLOB = "帳單分期"
_CTBC_INSTALLMENT_PRINCIPAL_EXACT_RE = re.compile(r"帳單分期")
_CTBC_INSTALLMENT_PRINCIPAL_PREFIX_GLOB = "帳單分期[^利]*"
_CTBC_INSTALLMENT_PRINCIPAL_PREFIX_RE = re.compile(r"帳單分期[^利].*", re.DOTALL)

PAYMENT_ROW_RULES: Final[Mapping[str, PaymentRowRule]] = MappingProxyType(
    {
        "CATHAY": PaymentRowRule(
            exact=("本行自動扣繳",),
            negative_suffixes=("繳款",),
            negative_prefixes=("帳單分期轉出款",),
            positive_globs=(
                (_CATHAY_INSTALLMENT_PRINCIPAL_GLOB, _CATHAY_INSTALLMENT_PRINCIPAL_RE),
            ),
        ),
        "CTBC": PaymentRowRule(
            positive_globs=(
                (
                    _CTBC_INSTALLMENT_PRINCIPAL_EXACT_GLOB,
                    _CTBC_INSTALLMENT_PRINCIPAL_EXACT_RE,
                ),
                (
                    _CTBC_INSTALLMENT_PRINCIPAL_PREFIX_GLOB,
                    _CTBC_INSTALLMENT_PRINCIPAL_PREFIX_RE,
                ),
            ),
        ),
        "ESUN": PaymentRowRule(exact=("感謝您辦理本行自動轉帳繳款！",)),
        "TAISHIN": PaymentRowRule(exact=("您的付款已收到，謝謝您！",)),
        "SINOPAC": PaymentRowRule(exact=("永豐自扣已入帳，謝謝！",)),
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
    """Return whether bank, trimmed merchant, and amount match a non-spending rule."""
    rule = PAYMENT_ROW_RULES.get(bank_code)
    if rule is None:
        return False

    trimmed = merchant.strip()
    if amount < 0:
        return (
            trimmed in rule.exact
            or trimmed.endswith(rule.negative_suffixes)
            or trimmed.startswith(rule.negative_prefixes)
        )
    if amount > 0:
        return any(
            pattern.fullmatch(trimmed) is not None for _, pattern in rule.positive_globs
        )
    return False


def exclude_payment_rows_condition(
    bank_code: Any,
    merchant: Any,
    amount: Any,
) -> ColumnElement[bool]:
    """Build a SQL condition that keeps every row except non-spending movements."""
    normalized_merchant = func.trim(merchant, _SURROUNDING_WHITESPACE)
    matches: list[ColumnElement[bool]] = []
    for code, rule in PAYMENT_ROW_RULES.items():
        negative_clauses = [
            *(normalized_merchant == value for value in rule.exact),
            *(
                normalized_merchant.endswith(suffix, autoescape=True)
                for suffix in rule.negative_suffixes
            ),
            *(
                normalized_merchant.startswith(prefix, autoescape=True)
                for prefix in rule.negative_prefixes
            ),
        ]
        if negative_clauses:
            matches.append(and_(bank_code == code, amount < 0, or_(*negative_clauses)))
        if rule.positive_globs:
            positive_clauses = [
                normalized_merchant.op("GLOB")(glob_pattern)
                for glob_pattern, _ in rule.positive_globs
            ]
            matches.append(and_(bank_code == code, amount > 0, or_(*positive_clauses)))
    return not_(or_(*matches))
