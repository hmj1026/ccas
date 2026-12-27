"""Unit tests for ccas.services.pipeline param sanitization."""

from __future__ import annotations

from ccas.services.pipeline import _sanitize_pipeline_params


def test_sanitize_pipeline_params_preserves_int_and_legacy_str_month() -> None:
    assert _sanitize_pipeline_params({"year": 2026, "month": 3, "force": True}) == {
        "year": 2026,
        "month": 3,
        "force": True,
    }
    assert _sanitize_pipeline_params({"month": "2026-03"}) == {"month": "2026-03"}
    # bool subclasses int in Python; must never be accepted for int/month fields.
    assert _sanitize_pipeline_params({"year": True, "month": False}) == {}
