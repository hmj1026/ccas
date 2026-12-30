"""Pipeline stage control tests.

Covers _validate_stage_range() for full range, partial range,
single stage, invalid names, and reversed order.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rq.timeouts import JobTimeoutException

from ccas.pipeline.orchestrator import STAGE_ORDER, _validate_stage_range, run_pipeline


def test_stage_order_sequence() -> None:
    assert STAGE_ORDER == ("ingest", "decrypt", "parse", "classify", "notify")


def test_validate_stage_range_selects_inclusive_slice() -> None:
    """from/to 皆為含端點的切片；未指定則取全範圍。"""
    cases: list[tuple[str | None, str | None, tuple[str, ...]]] = [
        (None, None, STAGE_ORDER),
        ("ingest", None, STAGE_ORDER),
        ("decrypt", None, ("decrypt", "parse", "classify", "notify")),
        ("notify", None, ("notify",)),
        (None, "notify", STAGE_ORDER),
        (None, "parse", ("ingest", "decrypt", "parse")),
        (None, "ingest", ("ingest",)),
        ("decrypt", "classify", ("decrypt", "parse", "classify")),
        ("parse", "parse", ("parse",)),
        ("parse", "classify", ("parse", "classify")),
    ]
    assert _validate_stage_range() == STAGE_ORDER
    for from_stage, to_stage, expected in cases:
        assert _validate_stage_range(from_stage, to_stage) == expected, (
            from_stage,
            to_stage,
        )

    for stage in STAGE_ORDER:
        assert _validate_stage_range(from_stage=stage)[0] == stage
        assert _validate_stage_range(to_stage=stage)[-1] == stage


def test_validate_stage_range_rejects_invalid_or_reversed() -> None:
    with pytest.raises(ValueError, match="無效的階段名稱.*'invalid'"):
        _validate_stage_range(from_stage="invalid")
    with pytest.raises(ValueError, match="無效的階段名稱.*'unknown'"):
        _validate_stage_range(to_stage="unknown")
    with pytest.raises(ValueError, match="必須在.*之前或相同"):
        _validate_stage_range(from_stage="classify", to_stage="decrypt")


async def test_job_timeout_stops_the_run_instead_of_failing_one_stage() -> None:
    decrypt = AsyncMock()
    with (
        patch(
            "ccas.pipeline.orchestrator.run_ingestion_job",
            side_effect=JobTimeoutException("out of time"),
        ),
        patch("ccas.pipeline.orchestrator.run_decryption_job", decrypt),
        pytest.raises(JobTimeoutException),
    ):
        await run_pipeline(AsyncMock(), lease=MagicMock(), notify_job=AsyncMock())
    decrypt.assert_not_awaited()
