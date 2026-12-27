"""Shared Pydantic value types backed by canonical domain normalizers."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator

from ccas.storage.paths import BANK_CODE_MAX_LENGTH, normalize_bank_code


def _validate_bank_code(value: str) -> str:
    return normalize_bank_code(value, max_length=BANK_CODE_MAX_LENGTH)


NormalizedBankCode = Annotated[str, AfterValidator(_validate_bank_code)]

__all__ = ["BANK_CODE_MAX_LENGTH", "NormalizedBankCode", "normalize_bank_code"]
