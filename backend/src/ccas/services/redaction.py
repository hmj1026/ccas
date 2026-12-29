"""Mask statement text and mail metadata before they leave CCAS (ADR-0001, ADR-0007).

Always mask the complete text and slice afterwards: a value cut by a slice border
is no longer recognisable.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.errors import CcasError
from ccas.services.identity import sanitize_text
from ccas.storage.bank_credentials import resolve_all_pdf_passwords

if TYPE_CHECKING:
    from ccas.config import Settings

logger = logging.getLogger(__name__)

_MIN_SECRET_CHARS = 6

# PDF extraction can put a space, line break or hyphen between any two characters
# (wide letter spacing, one box per character, wrapped lines).
_GAP = r"[\s-]{0,3}"
_INVISIBLE_MARKS = frozenset("\u034f") | {chr(code) for code in range(0xFE00, 0xFE10)}
_DASHES = dict.fromkeys((*range(0x2010, 0x2016), 0x2212), "-")

# No word boundaries: a CJK character counts as a word character, so ``\b`` misses
# values printed directly after a label. Lookaheads also find overlapping values.
# [A-Za-z] instead of IGNORECASE, which also lets [A-Z] match U+0130.
_ID_REGEX = re.compile(r"(?=([A-Za-z]\d{9}))")
# The lookbehind keeps rows such as "USD 1000 580000" readable.
_SPACED_ID_REGEX = re.compile(
    rf"(?<![A-Za-z])(?=([A-Za-z]{_GAP}[1289](?:{_GAP}\d){{8}}))"
)
_DIGIT_RUN_REGEX = re.compile(r"(\d(?:[ -]?\d){12,})")
_SPACED_CARD_REGEX = re.compile(
    r"(?=(\d{4}(?:[\s.-]{1,3}\d{4}){3}|\d{4}[\s.-]{1,3}\d{6}[\s.-]{1,3}\d{5}))"
)
_CREDENTIAL_REGEX = re.compile(
    r"((?:(?:password|passwd|token|session_secret|secret|bearer)\s*[:=]\s*)+\S+)",
    re.IGNORECASE,
)
# National ID letters in the order of their checksum codes 10 to 35.
_ID_LETTERS = "ABCDEFGHJKLMNPQRSTUVXYWZIO"


def _valid_id(value: str) -> bool:
    letter, *digits = (char for char in value if char.isalnum())
    code = _ID_LETTERS.index(letter.upper()) + 10
    numbers = [code // 10, code % 10, *map(int, digits)]
    weights = (1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1)
    return sum(n * w for n, w in zip(numbers, weights, strict=True)) % 10 == 0


def _valid_card(value: str) -> bool:
    digits = [int(char) for char in value if char.isdigit()]
    doubled = [sum(divmod(digit * 2, 10)) for digit in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


def _always(_value: str) -> bool:
    return True


def _normalize(text: str) -> str:
    visible = "".join(
        char
        for char in text
        if char.isspace()
        or (
            unicodedata.category(char) not in {"Cc", "Cf"}
            and char not in _INVISIBLE_MARKS
        )
    )
    return unicodedata.normalize("NFKC", visible).translate(_DASHES)


class RedactionSecretsError(CcasError):
    """Stored passwords could not be read, so no text may be returned."""


async def load_redaction_secrets(
    session: AsyncSession, settings: Settings
) -> tuple[str, ...]:
    """Return every stored PDF password, or raise if any of them is unreadable."""
    try:
        stored = await resolve_all_pdf_passwords(session, settings)
    except Exception as exc:
        logger.error("Redaction secrets unavailable (%s)", type(exc).__name__)
        raise RedactionSecretsError(
            "Stored passwords could not be read for masking."
        ) from None
    values = [value for _code, candidates in stored for value in candidates]
    return tuple(dict.fromkeys((*values, *settings.pdf_password_env_values())))


def _secret_regex(secrets: Iterable[str]) -> re.Pattern[str] | None:
    values = {_normalize(secret).strip() for secret in secrets}
    alternatives: list[str] = []
    for value in sorted(values, key=len, reverse=True):
        if len(value) < _MIN_SECRET_CHARS:
            continue
        chars = re.sub(r"[\s-]", "", value)
        alternatives.append(
            _GAP.join(map(re.escape, chars))
            if len(chars) >= _MIN_SECRET_CHARS
            else re.escape(value)
        )
    if not alternatives:
        return None
    return re.compile(f"(?=({'|'.join(alternatives)}))", re.IGNORECASE)


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Mask stored passwords, national IDs, card numbers and credentials.

    All patterns run on the same normalised text and overlapping matches merge, so
    masking one value never leaves the rest of another one readable. IDs and cards
    with unusual gaps count only when their checksum fits; otherwise ordinary number
    columns would disappear.
    """
    normalized = _normalize(text)
    # Priority order: the first kind names the placeholder of a merged span.
    patterns = (
        (_secret_regex(secrets), _always, "[REDACTED_SECRET]"),
        (_ID_REGEX, _always, "[REDACTED_ID]"),
        (_SPACED_ID_REGEX, _valid_id, "[REDACTED_ID]"),
        (_DIGIT_RUN_REGEX, _always, "[REDACTED_PAN]"),
        (_SPACED_CARD_REGEX, _valid_card, "[REDACTED_PAN]"),
        (_CREDENTIAL_REGEX, _always, "[REDACTED_CREDENTIAL]"),
    )
    spans = sorted(
        (*match.span(1), priority)
        for priority, (pattern, accepts, _placeholder) in enumerate(patterns)
        if pattern is not None
        for match in pattern.finditer(normalized)
        if accepts(match[1])
    )
    merged: list[tuple[int, int, int]] = []
    for start, end, priority in spans:
        if merged and start < merged[-1][1]:
            last_start, last_end, last_priority = merged[-1]
            merged[-1] = (last_start, max(last_end, end), min(last_priority, priority))
        else:
            merged.append((start, end, priority))

    parts: list[str] = []
    position = 0
    for start, end, priority in merged:
        parts += (normalized[position:start], patterns[priority][2])
        position = end
    parts.append(normalized[position:])
    return sanitize_text("".join(parts))
