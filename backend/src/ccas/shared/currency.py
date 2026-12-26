"""Foreign-currency statement balances, shared by parser output and reminders."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class ForeignCurrencyBalance:
    """非臺幣幣別的帳單摘要應繳餘額。"""

    currency: str
    total_amount: Decimal
    min_payment: Decimal | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.currency, str)
            or not _ISO_CURRENCY_RE.fullmatch(self.currency)
            or self.currency == "TWD"
        ):
            raise ValueError(f"Invalid foreign currency: {self.currency!r}")
        if (
            not isinstance(self.total_amount, Decimal)
            or not self.total_amount.is_finite()
        ):
            raise ValueError(f"Invalid foreign total_amount: {self.total_amount!r}")
        if self.min_payment is not None and (
            not isinstance(self.min_payment, Decimal)
            or not self.min_payment.is_finite()
        ):
            raise ValueError(f"Invalid foreign min_payment: {self.min_payment!r}")
