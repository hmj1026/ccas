"""Canonical bank-specific rules for transaction-kind classification."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal


class TransactionKind(StrEnum):
    """Whether a transaction is spending, a bill payment, or installment principal."""

    SPENDING = "spending"
    PAYMENT = "payment"
    INSTALLMENT_PRINCIPAL = "installment_principal"


@dataclass(frozen=True)
class TransactionKindRule:
    """A single bank, amount-sign, and normalized-merchant match."""

    amount_sign: Literal[-1, 1]
    pattern: re.Pattern[str]
    kind: TransactionKind


def _exact(
    value: str, kind: TransactionKind = TransactionKind.PAYMENT
) -> TransactionKindRule:
    return TransactionKindRule(-1, re.compile(re.escape(value)), kind)


PAYMENT_ROW_RULES: Final[Mapping[str, tuple[TransactionKindRule, ...]]] = (
    MappingProxyType(
        {
            "CATHAY": (
                _exact("本行自動扣繳"),
                TransactionKindRule(
                    -1, re.compile(r".*繳款", re.DOTALL), TransactionKind.PAYMENT
                ),
                TransactionKindRule(
                    -1,
                    re.compile(r"帳單分期轉出款.*", re.DOTALL),
                    TransactionKind.INSTALLMENT_PRINCIPAL,
                ),
                TransactionKindRule(
                    1,
                    re.compile(r"帳單分期 [0-9]{2}/[0-9]{2}"),
                    TransactionKind.INSTALLMENT_PRINCIPAL,
                ),
            ),
            "CTBC": (
                TransactionKindRule(
                    1,
                    re.compile(r"帳單分期"),
                    TransactionKind.INSTALLMENT_PRINCIPAL,
                ),
                TransactionKindRule(
                    1,
                    re.compile(r"帳單分期[^利].*", re.DOTALL),
                    TransactionKind.INSTALLMENT_PRINCIPAL,
                ),
            ),
            "ESUN": (_exact("感謝您辦理本行自動轉帳繳款！"),),
            "TAISHIN": (
                _exact("您的付款已收到，謝謝您！"),
                _exact("台新自動扣款"),
                _exact("台新銀行帳戶自動轉帳扣繳台新信用 卡款"),
                _exact("Richart數位銀行繳款"),
                _exact("CASH PAYMENT TSB-DD"),
            ),
            "SINOPAC": (_exact("永豐自扣已入帳，謝謝！"),),
            "FUBON": (_exact("自動扣繳"),),
        }
    )
)


def classify_transaction(bank_code: str, merchant: str, amount: int) -> TransactionKind:
    """Classify one parsed transaction using the canonical bank-specific rules."""
    amount_sign: Literal[-1, 1] | None
    if amount < 0:
        amount_sign = -1
    elif amount > 0:
        amount_sign = 1
    else:
        amount_sign = None

    if amount_sign is None:
        return TransactionKind.SPENDING

    trimmed_merchant = merchant.strip()
    for rule in PAYMENT_ROW_RULES.get(bank_code, ()):
        if rule.amount_sign == amount_sign and rule.pattern.fullmatch(trimmed_merchant):
            return rule.kind
    return TransactionKind.SPENDING
