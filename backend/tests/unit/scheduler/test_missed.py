"""Unit tests for ``ccas.scheduler.missed.latest_daily_slot``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from ccas.scheduler.missed import latest_daily_slot, run_missed_ingestion_check
from tests.conftest import build_test_settings

_TW_TZ = timezone(timedelta(hours=8))
_LONDON = ZoneInfo("Europe/London")


def test_latest_daily_slot_is_today_midnight_after_midnight() -> None:
    now = datetime(2026, 12, 30, 10, 0, tzinfo=_TW_TZ)

    assert latest_daily_slot(now) == datetime(2026, 12, 30, 0, 0, tzinfo=_TW_TZ)


def test_latest_daily_slot_at_exact_midnight_is_that_instant() -> None:
    now = datetime(2026, 12, 30, 0, 0, tzinfo=_TW_TZ)

    assert latest_daily_slot(now) == datetime(2026, 12, 30, 0, 0, tzinfo=_TW_TZ)


def test_latest_daily_slot_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        latest_daily_slot(datetime(2026, 12, 30, 10, 0))


def test_latest_daily_slot_uses_dst_offset_on_fall_back_day() -> None:
    now = datetime(2026, 10, 25, 10, 0, tzinfo=_LONDON)

    slot = latest_daily_slot(now)

    assert slot.isoformat() == "2026-10-25T00:00:00+01:00"
    assert slot.astimezone(UTC) == datetime(2026, 10, 24, 23, 0, tzinfo=UTC)


def test_latest_daily_slot_uses_dst_offset_on_spring_forward_day() -> None:
    now = datetime(2026, 3, 29, 10, 0, tzinfo=_LONDON)

    slot = latest_daily_slot(now)

    assert slot.isoformat() == "2026-03-29T00:00:00+00:00"
    assert slot.astimezone(UTC) == datetime(2026, 3, 29, 0, 0, tzinfo=UTC)


def test_run_missed_ingestion_check_uses_apscheduler_local_zone() -> None:
    captured: list[datetime] = []

    async def _fake_detect(
        _session,
        *,
        now: datetime,
        catch_up_enabled: bool,
        missed_slot: datetime | None,
    ):
        assert missed_slot is None
        captured.append(now)
        return None

    fake_session = AsyncMock()
    fake_session.__aenter__.return_value = fake_session
    fake_session.__aexit__.return_value = None
    fake_engine = MagicMock()
    fake_engine.dispose = AsyncMock()

    with (
        patch("ccas.scheduler.missed.get_localzone", return_value=_LONDON),
        patch(
            "ccas.scheduler.missed.get_settings",
            return_value=build_test_settings(),
        ),
        patch("ccas.scheduler.missed.detect_and_record", side_effect=_fake_detect),
        patch(
            "ccas.storage.database.get_session_factory",
            return_value=lambda: fake_session,
        ),
        patch("ccas.storage.database.get_engine", return_value=fake_engine),
    ):
        assert run_missed_ingestion_check() is None

    assert len(captured) == 1
    assert captured[0].tzinfo == _LONDON
    fake_engine.dispose.assert_awaited_once()
