"""Merchant text shared by parsing and Merchant Correction (ADR-0006)."""

from __future__ import annotations

UNREADABLE_MERCHANT_PLACEHOLDER = "商家名稱無法辨識"
"""Written when a parser cannot read a row's merchant; never a parsed merchant text."""


def parsed_text_of(merchant: str, parsed_merchant: str | None) -> str:
    """A transaction's parsed merchant text: ``merchant`` when no correction applies.

    SQL counterpart: ``services.merchant_corrections.parsed_text_of_transaction``.
    """
    return parsed_merchant if parsed_merchant is not None else merchant
