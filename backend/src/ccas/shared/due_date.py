"""Display text for a bill's due date, which a bill with no payment due lacks."""

from __future__ import annotations

from datetime import date

NO_PAYMENT_DUE_LABEL = "無需繳款"
"""Shown where the due date would be for a bill the bank marked 無需繳款."""


def format_due_date(due_date: date | None) -> str:
    """ISO date, or :data:`NO_PAYMENT_DUE_LABEL` when the bill has no due date."""
    return due_date.isoformat() if due_date is not None else NO_PAYMENT_DUE_LABEL
