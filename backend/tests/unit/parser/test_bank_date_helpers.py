"""Characterization tests: every bank parser resolves transaction dates alike.

All seven parsers infer the missing year of an ``MM/DD`` date from the
statement's billing month: a month later than the billing month belongs to
the previous year. These tests pin each parser's helper behaviour so the
shared transaction-date module can replace the per-bank copies safely.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

import pytest

from ccas.parser.banks import (
    cathay_v1,
    ctbc_v1,
    esun_v1,
    fubon_v1,
    sinopac_v1,
    taishin_v1,
    ubot_v1,
)

DateFn = Callable[..., date | None]

_MMDD: dict[str, DateFn] = {
    "ctbc": ctbc_v1._parse_mmdd,
    "cathay": cathay_v1._parse_mmdd,
    "esun": esun_v1._parse_mmdd,
    "fubon": fubon_v1._parse_mmdd,
    "sinopac": sinopac_v1._parse_mmdd,
    "taishin": taishin_v1._parse_mmdd,
    "ubot": ubot_v1._parse_mmdd,
}

_PARSE_DATE: dict[str, DateFn] = {
    "cathay": cathay_v1._parse_date,
    "esun": esun_v1._parse_date,
    "fubon": fubon_v1._parse_date,
    "sinopac": sinopac_v1._parse_date,
    "taishin": taishin_v1._parse_date,
    "ubot": ubot_v1._parse_date,
}

_LOOSE: dict[str, DateFn] = {
    "esun": esun_v1._parse_mmdd_loose,
    "ubot": ubot_v1._parse_mmdd_loose,
}

_YEAR_CASES = [
    pytest.param("12/25", 2026, 1, date(2025, 12, 25), id="cross-year"),
    pytest.param("01/05", 2026, 1, date(2026, 1, 5), id="same-month"),
    pytest.param("02/10", 2026, 3, date(2026, 2, 10), id="earlier-month"),
    pytest.param("02/29", 2024, 3, date(2024, 2, 29), id="leap-day"),
    pytest.param("12/25", 2026, 0, date(2026, 12, 25), id="no-billing-month"),
]


@pytest.mark.parametrize("bank", sorted(_MMDD))
@pytest.mark.parametrize(("raw", "year", "month", "expected"), _YEAR_CASES)
def test_mmdd_resolves_year(
    bank: str, raw: str, year: int, month: int, expected: date
) -> None:
    assert _MMDD[bank](raw, year, month) == expected


@pytest.mark.parametrize("bank", sorted(_MMDD))
def test_mmdd_rejects_unpadded_text(bank: str) -> None:
    assert _MMDD[bank]("1/5", 2026, 1) is None


@pytest.mark.parametrize("bank", sorted(_MMDD))
def test_mmdd_raises_on_impossible_day(bank: str) -> None:
    with pytest.raises(ValueError):
        _MMDD[bank]("02/30", 2026, 3)


@pytest.mark.parametrize("bank", sorted(_PARSE_DATE))
@pytest.mark.parametrize(("raw", "year", "month", "expected"), _YEAR_CASES)
def test_parse_date_resolves_mmdd_year(
    bank: str, raw: str, year: int, month: int, expected: date
) -> None:
    assert _PARSE_DATE[bank](raw, year, month) == expected


@pytest.mark.parametrize("bank", sorted(_PARSE_DATE))
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("2025/12/25", date(2025, 12, 25), id="explicit-ad-year"),
        pytest.param("114/12/25", date(2025, 12, 25), id="explicit-roc-year"),
        pytest.param("1/5", date(2026, 1, 5), id="unpadded"),
    ],
)
def test_parse_date_explicit_and_unpadded(bank: str, raw: str, expected: date) -> None:
    # Explicit years are never shifted, even when later than the billing month.
    assert _PARSE_DATE[bank](raw, 2026, 1) == expected


@pytest.mark.parametrize("bank", sorted(_PARSE_DATE))
@pytest.mark.parametrize("raw", ["02/30", "x/5", "1/2/3/4", "2025", "114/13/01"])
def test_parse_date_returns_none_on_invalid(bank: str, raw: str) -> None:
    assert _PARSE_DATE[bank](raw, 2026, 3) is None


@pytest.mark.parametrize("bank", sorted(_LOOSE))
@pytest.mark.parametrize(("raw", "year", "month", "expected"), _YEAR_CASES)
def test_loose_resolves_year(
    bank: str, raw: str, year: int, month: int, expected: date
) -> None:
    assert _LOOSE[bank](raw, year, month) == expected


@pytest.mark.parametrize("bank", sorted(_LOOSE))
def test_loose_accepts_unpadded(bank: str) -> None:
    assert _LOOSE[bank]("1/5", 2026, 1) == date(2026, 1, 5)


@pytest.mark.parametrize("bank", sorted(_LOOSE))
@pytest.mark.parametrize("raw", ["2/30", "x/5", "2026/1/5"])
def test_loose_returns_none_on_invalid(bank: str, raw: str) -> None:
    assert _LOOSE[bank](raw, 2026, 3) is None
