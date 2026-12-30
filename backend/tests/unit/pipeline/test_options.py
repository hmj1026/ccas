"""PipelineOptions unit tests.

Covers defaults, parameter combinations, gmail_date_filter edge cases,
and serialization round-trip.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

import pytest

from ccas.pipeline.options import PipelineOptions


@contextmanager
def _today(value: date) -> Iterator[None]:
    """固定 ``ccas.shared.pipeline_types`` 看到的今天日期。"""
    with patch("ccas.shared.pipeline_types.date") as mock_date:
        mock_date.today.return_value = value
        mock_date.side_effect = lambda *args, **kw: date(*args, **kw)
        yield


def test_construction_defaults_and_frozen() -> None:
    """預設值皆為空、可部分指定欄位，且實例不可變。"""
    opts = PipelineOptions()
    assert opts.force is False
    assert opts.bank_code is None
    assert opts.year is None
    assert opts.month is None
    assert opts.from_stage is None
    assert opts.to_stage is None
    with pytest.raises(AttributeError):
        opts.force = True  # type: ignore[misc]

    partial = PipelineOptions(force=True, bank_code="CTBC")
    assert (partial.force, partial.bank_code, partial.year, partial.month) == (
        True,
        "CTBC",
        None,
        None,
    )

    for kwargs in [
        {"from_stage": "decrypt"},
        {"to_stage": "parse"},
        {"from_stage": "decrypt", "to_stage": "classify"},
    ]:
        staged = PipelineOptions(**kwargs)  # type: ignore[arg-type]
        assert staged.from_stage == kwargs.get("from_stage"), kwargs
        assert staged.to_stage == kwargs.get("to_stage"), kwargs


def test_year_month_validation_bounds() -> None:
    """month 必須 1-12、year 必須 2000-2099，邊界值合法。"""
    opts = PipelineOptions(year=2026, month=3)
    assert (opts.year, opts.month) == (2026, 3)
    for month in (1, 12):
        assert PipelineOptions(month=month).month == month
    for year in (2000, 2099):
        assert PipelineOptions(year=year).year == year

    for month in (0, -1, 13, 100):
        with pytest.raises(ValueError, match="month must be 1-12"):
            PipelineOptions(month=month)
    for year in (0, 1999, 2100, -1, 9999):
        with pytest.raises(ValueError, match="year must be 2000-2099"):
            PipelineOptions(year=year)


def test_date_range() -> None:
    """date_range 回傳 [起, 迄) 區間；未指定年月回 None；僅月份時採今年。"""
    assert PipelineOptions().date_range() is None
    for opts, expected in [
        (PipelineOptions(year=2026, month=3), (date(2026, 3, 1), date(2026, 4, 1))),
        (PipelineOptions(year=2026), (date(2026, 1, 1), date(2027, 1, 1))),
        (PipelineOptions(year=2026, month=12), (date(2026, 12, 1), date(2027, 1, 1))),
    ]:
        assert opts.date_range() == expected, opts

    with _today(date(2026, 4, 1)):
        assert PipelineOptions(month=3).date_range() == (
            date(2026, 3, 1),
            date(2026, 4, 1),
        )


def test_gmail_date_filter() -> None:
    """未限定時套用 lookback（0 表示不限），限定年月時以前一日/次月起日界定。"""
    unscoped = PipelineOptions()
    assert (
        unscoped.gmail_date_filter(lookback_days=120, today=date(2026, 12, 7))
        == "after:2026/08/09"
    )
    assert unscoped.gmail_date_filter(lookback_days=0, today=date(2026, 12, 7)) == ""

    for opts, expected in [
        (PipelineOptions(year=2026, month=3), "after:2026/02/28 before:2026/04/01"),
        (PipelineOptions(year=2026), "after:2025/12/31 before:2027/01/01"),
        (PipelineOptions(year=2026, month=12), "after:2026/11/30 before:2027/01/01"),
        (PipelineOptions(year=2026, month=1), "after:2025/12/31 before:2026/02/01"),
        # Feb 2024 has 29 days (leap year); Feb 2025 has 28 days
        (PipelineOptions(year=2024, month=3), "after:2024/02/29 before:2024/04/01"),
        (PipelineOptions(year=2025, month=3), "after:2025/02/28 before:2025/04/01"),
        (PipelineOptions(year=2026, month=2), "after:2026/01/31 before:2026/03/01"),
    ]:
        assert opts.gmail_date_filter(lookback_days=120) == expected, opts

    with _today(date(2026, 4, 1)):
        assert (
            PipelineOptions(month=3).gmail_date_filter(lookback_days=120)
            == "after:2026/02/28 before:2026/04/01"
        )


def test_serialization_round_trip() -> None:
    """to_dict / from_dict 欄位完整、空輸入回預設值且可往返。"""
    opts = PipelineOptions(force=True, bank_code="CTBC", year=2026, month=3)
    assert opts.to_dict() == {
        "force": True,
        "bank_code": "CTBC",
        "year": 2026,
        "month": 3,
        "from_stage": None,
        "to_stage": None,
    }
    staged = PipelineOptions(from_stage="parse", to_stage="notify").to_dict()
    assert (staged["from_stage"], staged["to_stage"]) == ("parse", "notify")

    restored = PipelineOptions.from_dict(
        {"force": True, "bank_code": "CTBC", "year": 2026, "month": 3}
    )
    assert restored == opts
    restored_stages = PipelineOptions.from_dict(
        {"from_stage": "decrypt", "to_stage": "classify"}
    )
    assert (restored_stages.from_stage, restored_stages.to_stage) == (
        "decrypt",
        "classify",
    )
    assert PipelineOptions.from_dict(None) == PipelineOptions()
    assert PipelineOptions.from_dict({}) == PipelineOptions()

    for original in [
        PipelineOptions(force=True, bank_code="ESUN", year=2025),
        PipelineOptions(from_stage="parse", to_stage="classify"),
    ]:
        assert PipelineOptions.from_dict(original.to_dict()) == original


def test_attachment_id_defaults_to_none_and_round_trips():
    assert "attachment_id" not in PipelineOptions().to_dict()
    params = PipelineOptions(attachment_id=7).to_dict()
    assert params["attachment_id"] == 7
    assert PipelineOptions.from_dict(params).attachment_id == 7
    assert PipelineOptions.from_dict({}).attachment_id is None
    with pytest.raises(ValueError):
        PipelineOptions(attachment_id=0)
