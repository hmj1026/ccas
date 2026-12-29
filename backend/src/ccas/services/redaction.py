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

# No word boundaries: a CJK character counts as a word character, so ``\b`` misses
# values printed directly after a label. Lookaheads also find overlapping values.
_ID_REGEX = re.compile(r"(?=([A-Z]\d{9}))", re.IGNORECASE)
_DIGIT_RUN_REGEX = re.compile(r"(\d(?:[ -]?\d){12,})")
_CREDENTIAL_REGEX = re.compile(
    r"((?:(?:password|passwd|token|session_secret|secret|bearer)\s*[:=]\s*)+\S+)",
    re.IGNORECASE,
)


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
    values = {unicodedata.normalize("NFKC", secret).strip() for secret in secrets}
    literals = sorted(
        (value for value in values if len(value) >= _MIN_SECRET_CHARS),
        key=len,
        reverse=True,
    )
    if not literals:
        return None
    return re.compile(f"(?=({'|'.join(map(re.escape, literals))}))", re.IGNORECASE)


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Mask stored passwords, national IDs, card numbers and credentials.

    All patterns run on the same normalised text and overlapping matches merge, so
    masking one value never leaves the rest of another one readable.
    """
    normalized = unicodedata.normalize("NFKC", text)
    # Priority order: the first kind names the placeholder of a merged span.
    patterns = (
        (_secret_regex(secrets), "[REDACTED_SECRET]"),
        (_ID_REGEX, "[REDACTED_ID]"),
        (_DIGIT_RUN_REGEX, "[REDACTED_PAN]"),
        (_CREDENTIAL_REGEX, "[REDACTED_CREDENTIAL]"),
    )
    spans = sorted(
        (*match.span(1), priority)
        for priority, (pattern, _placeholder) in enumerate(patterns)
        if pattern is not None
        for match in pattern.finditer(normalized)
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
        parts += (normalized[position:start], patterns[priority][1])
        position = end
    parts.append(normalized[position:])
    return sanitize_text("".join(parts))
