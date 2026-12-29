"""Reconciliation identity calculation and sensitive data checks.

Implements canonical percent-encoding and stable reconciliation keys for
Bill and Transaction entities per specs/reconciliation-identity/spec.md.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Sequence
from datetime import date

from ccas.services.query_errors import AgentQueryError, QueryErrorKind

# ``\b`` counts CJK characters as word characters, so it misses values printed right
# after a Chinese label. ASCII letters still join a number: about 2% of random run ids
# hold 13 digits in a row, and one match blocks the whole query result.
# Matches full PAN (13 to 19 digits, possibly with separators like spaces or hyphens)
PAN_REGEX = re.compile(r"(?<![\dA-Za-z_])(?:\d[ -]?){12,18}\d(?![\dA-Za-z_])")

# Longest run of digit groups; it can hold several PAN_REGEX matches that overlap.
_DIGIT_GROUPS_REGEX = re.compile(r"(?<![\dA-Za-z_])\d(?:[ -]?\d)*(?![\dA-Za-z_])")

# Visa, Mastercard, JCB, UnionPay, Discover, Amex and Diners numbers, also inside a
# longer number. The issuer prefix keeps most transaction numbers out.
_ISSUED_CARD_REGEX = re.compile(
    r"(?=((?:4\d|5[1-5]|2[2-7]|35|62|65)\d{14}|6011\d{12}|3[47]\d{13}|3[0689]\d{12}))"
)

# Matches credential-labeled tokens/passwords/secrets, also as the end of a longer
# name such as ``client_secret``
CREDENTIAL_REGEX = re.compile(
    r"(?i)(?:password|passwd|token|session_secret|secret|bearer)\s*[:=]\s*\S+"
)


CARD_LAST4_REGEX = re.compile(r"^[0-9]{4}$")


def _has_card_checksum(digits: str) -> bool:
    values = [int(char) for char in digits]
    doubled = [sum(divmod(value * 2, 10)) for value in values[-2::-2]]
    return (sum(values[-1::-2]) + sum(doubled)) % 10 == 0


def _is_or_holds_card(digits: str) -> bool:
    return _has_card_checksum(digits) or any(
        _has_card_checksum(match[1]) for match in _ISSUED_CARD_REGEX.finditer(digits)
    )


def _contains_card_number(text: str) -> bool:
    """Try every span of neighbouring groups: ``500 4111111111111111`` is also one
    19-digit match, whose checksum says nothing about the card number inside it."""
    for run in _DIGIT_GROUPS_REGEX.finditer(text):
        # str(int()) turns full-width digits into ASCII for the issuer prefix.
        groups = [
            "".join(str(int(char)) for char in group)
            for group in re.split("[ -]", run.group(0))
        ]
        for start in range(len(groups)):
            digits = ""
            for group in groups[start:]:
                digits += group
                if len(digits) > 19:
                    break
                if len(digits) >= 13 and _is_or_holds_card(digits):
                    return True
    return False


def contains_sensitive_data(text: str | None) -> bool:
    """Check if text contains credential tokens or full PANs.

    A hit blocks the whole query result, so a number counts as a PAN only when its
    checksum fits or it holds an issued card number. ``sanitize_text`` masks every
    13 to 19 digit number instead.
    """
    if not text:
        return False

    # Check for credentials
    if CREDENTIAL_REGEX.search(text):
        return True

    return _contains_card_number(text)


def sanitize_text(text: str | None) -> str:
    """Mask credentials and full PANs across text fields."""
    if not text:
        return ""

    # Redact credential patterns
    sanitized = CREDENTIAL_REGEX.sub("[REDACTED_CREDENTIAL]", text)

    # Redact PAN patterns
    def _mask_pan(match: re.Match[str]) -> str:
        s = match.group(0)
        digits = re.sub(r"\D", "", s)
        if 13 <= len(digits) <= 19:
            return "[REDACTED_PAN]"
        return s

    return PAN_REGEX.sub(_mask_pan, sanitized)


def canonical_quote(value: str) -> str:
    """Canonical percent-encoding preserving only [A-Za-z0-9._~-].

    All other bytes are encoded as uppercase %HH.
    """
    return urllib.parse.quote(str(value), safe="-._~")


def build_bill_reconciliation_key(
    bank_code: str,
    billing_month: str,
    card_last4s: Sequence[str],
    due_date: date | None,
) -> str:
    """Derive Bill reconciliation key.

    Helper itself sorts and deduplicates nonempty ASCII four-digit cards.
    Format:
    - With cards: {bank_code}:{billing_month}:{sorted_last4s}
    - No cards:   {bank_code}:{billing_month}:due-{due_date.isoformat()}
    - No cards and no due date (bank marked 無需繳款):
                  {bank_code}:{billing_month}:no-due
    """
    if contains_sensitive_data(bank_code) or contains_sensitive_data(billing_month):
        raise AgentQueryError(QueryErrorKind.SENSITIVE_BILL_DATA)

    encoded_bank = canonical_quote(bank_code)
    encoded_month = canonical_quote(billing_month)

    clean_cards: list[str] = sorted(
        {c for c in card_last4s if c and CARD_LAST4_REGEX.match(c)}
    )
    if clean_cards:
        cards_str = ",".join(canonical_quote(c) for c in clean_cards)
        return f"{encoded_bank}:{encoded_month}:{cards_str}"

    if due_date is None:
        # (bank_code, billing_month) is unique, so a fixed suffix stays stable.
        return f"{encoded_bank}:{encoded_month}:no-due"
    fallback = canonical_quote(f"due-{due_date.isoformat()}")
    return f"{encoded_bank}:{encoded_month}:{fallback}"


def build_transaction_reconciliation_key(
    bill_id: int,
    trans_date: date,
    amount: int,
    merchant: str,
    dup_ordinal: int = 1,
) -> str:
    """Derive Transaction reconciliation key.

    Format:
    - Base: {bill_id}:{trans_date}:{amount}:{merchant}
    - Duplicate: {base}#{dup_ordinal} for dup_ordinal >= 2
    """
    if contains_sensitive_data(merchant):
        raise AgentQueryError(QueryErrorKind.SENSITIVE_TRANSACTION_MERCHANT)

    encoded_bill_id = canonical_quote(str(bill_id))
    encoded_date = canonical_quote(trans_date.isoformat())
    encoded_amount = canonical_quote(str(amount))
    encoded_merchant = canonical_quote(merchant)

    base_key = f"{encoded_bill_id}:{encoded_date}:{encoded_amount}:{encoded_merchant}"
    if dup_ordinal > 1:
        return f"{base_key}#{dup_ordinal}"
    return base_key
