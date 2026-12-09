"""Fixtures shared by the unit, integration, and e2e test suites."""

import os
from collections.abc import Callable, Mapping
from typing import Any
from unittest.mock import patch

import pytest

from ccas.config import Settings


@pytest.fixture(autouse=True)
def _pin_ocr_unavailable(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin OCR availability to the CI default (no tesseract).

    ``is_ocr_available()`` probes the host PATH, so unpatched tests would take a
    different code path on a developer machine than in CI; mark tests that
    exercise the probe itself with ``real_ocr_probe`` to opt out. A test opting
    into the OCR path must also patch the functions that run tesseract
    (``extract_text_from_image``, and ``_ocr_page_full`` in ``ctbc_v1``),
    because pinning availability to ``True`` alone still reaches the host
    binary.
    """
    if request.node.get_closest_marker("real_ocr_probe") is not None:
        return
    monkeypatch.setattr("ccas.parser.ocr.is_ocr_available", lambda: False, raising=True)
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
