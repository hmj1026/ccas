"""Fixtures shared by the unit, integration, and e2e test suites."""

import os
from collections.abc import Callable, Mapping
from typing import Any
from unittest.mock import patch

import pytest

from ccas.config import Settings


@pytest.fixture(autouse=True)
def _pin_ctbc_ocr_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin CTBC OCR availability to the CI default (no tesseract).

    ``is_ocr_available()`` probes the host PATH, so a test that forgets to patch
    it takes a different CTBC path on a developer machine than in CI. Tests that
    need the OCR path must patch ``ccas.parser.banks.ctbc_v1.is_ocr_available``
    to ``True`` explicitly; that patch overrides this default.
    """
    monkeypatch.setattr(
        "ccas.parser.banks.ctbc_v1.is_ocr_available", lambda: False, raising=True
    )


@pytest.fixture
def ingestion_settings_factory() -> Callable[..., Settings]:
    """Build real Settings independently of dotenv and host env.

    ``bank_credential_overrides`` feeds explicit credential values into the
    Settings credential map for tests that previously stubbed that lookup.
    """

    def build(
        *,
        bank_credential_overrides: Mapping[tuple[str, str], str] | None = None,
        **overrides: Any,
    ) -> Settings:
        values = {"api_token": "test-token", **overrides}
        credential_env = {
            f"{bank_code}_{key}".upper(): value
            for (bank_code, key), value in (bank_credential_overrides or {}).items()
        }
        with patch.dict(os.environ, credential_env, clear=True):
            return Settings(_env_file=None, **values)

    return build
