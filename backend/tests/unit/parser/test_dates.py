"""Shared transaction-date rules (``ccas.parser.dates``)."""

from __future__ import annotations

from datetime import date

import pytest

from ccas.parser.dates import (
    parse_full_date_token,
    parse_labelled_closing_date,
    parse_mmdd,
    parse_mmdd_loose,
    parse_mmdd_on_or_before,
    parse_slash_date,
    resolve_year,
    to_ad_year,
)


class TestResolveYear:
    @pytest.mark.parametrize(
        ("month", "billing_month", "expected"),
        [
            (12, 1, 2025),  # December on a January statement: previous year
            (2, 1, 2025),  # any month after the billing month rolls back
            (1, 1, 2026),  # the billing month itself stays
            (3, 12, 2026),
            (12, 0, 2026),  # billing month unknown: never shift
        ],
    )
    def test_rolls_back_months_after_billing_month(
        self, month: int, billing_month: int, expected: int
    ) -> None:
        assert resolve_year(month, 2026, billing_month) == expected


class TestToAdYear:
    @pytest.mark.parametrize(
        ("year", "expected"), [(114, 2025), (99, 2010), (2025, 2025), (199, 2110)]
    )
    def test_converts_roc_years_only(self, year: int, expected: int) -> None:
        assert to_ad_year(year) == expected


class TestParseMmdd:
    def test_cross_year(self) -> None:
        assert parse_mmdd("12/31", 2026, 1) == date(2025, 12, 31)

    def test_pattern_miss_returns_none(self) -> None:
        assert parse_mmdd("1/5", 2026, 1) is None
        assert parse_mmdd(" 01/05", 2026, 1) is None

    def test_impossible_day_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_mmdd("02/29", 2026, 3)


class TestParseMmddLoose:
    def test_unpadded_cross_year(self) -> None:
        assert parse_mmdd_loose("12/5", 2026, 2) == date(2025, 12, 5)

    @pytest.mark.parametrize("raw", ["2/29", "x/1", "1/2/3", ""])
    def test_invalid_returns_none(self, raw: str) -> None:
        assert parse_mmdd_loose(raw, 2026, 3) is None


class TestParseMmddOnOrBefore:
    @pytest.mark.parametrize(
        ("raw", "latest", "expected"),
        [
            ("12/19", date(2031, 12, 19), date(2031, 12, 19)),  # the day itself
            ("12/20", date(2031, 12, 19), date(2030, 12, 20)),  # a day later
            ("11/5", date(2031, 12, 19), date(2031, 11, 5)),
            ("12/25", date(2032, 1, 19), date(2031, 12, 25)),
            ("02/29", date(2032, 3, 19), date(2032, 2, 29)),
        ],
    )
    def test_uses_latest_year_not_after_the_limit(
        self, raw: str, latest: date, expected: date
    ) -> None:
        assert parse_mmdd_on_or_before(raw, latest) == expected

    @pytest.mark.parametrize("raw", ["02/29", "13/1", "x/1", "1/2/3", ""])
    def test_invalid_returns_none(self, raw: str) -> None:
        assert parse_mmdd_on_or_before(raw, date(2031, 12, 19)) is None


class TestParseSlashDate:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("12/25", date(2025, 12, 25)),
            ("2026/12/25", date(2026, 12, 25)),  # explicit year never shifts
            ("114/02/28", date(2025, 2, 28)),
        ],
    )
    def test_parses(self, raw: str, expected: date) -> None:
        assert parse_slash_date(raw, 2026, 1) == expected

    @pytest.mark.parametrize("raw", ["02/30", "a/b", "2026", "1/2/3/4", "114/13/1"])
    def test_invalid_returns_none(self, raw: str) -> None:
        assert parse_slash_date(raw, 2026, 3) is None


class TestParseFullDateToken:
    def test_parses_valid_roc_date(self) -> None:
        assert parse_full_date_token("116/06/14") == date(2027, 6, 14)

    @pytest.mark.parametrize("raw", ["000/06/14", "999/06/14"])
    def test_rejects_roc_year_outside_statement_range(self, raw: str) -> None:
        assert parse_full_date_token(raw) is None

    def test_rejects_impossible_date(self) -> None:
        assert parse_full_date_token("116/02/30") is None


class TestParseLabelledClosingDate:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("帳單結帳日 115/05/15", date(2026, 5, 15)),
            ("結帳日: 99/03/25", date(2010, 3, 25)),
            ("帳單結帳日2026/03/25", date(2026, 3, 25)),
        ],
    )
    def test_parses_labelled_roc_and_gregorian_dates(
        self, text: str, expected: date
    ) -> None:
        assert parse_labelled_closing_date(text, "結帳日") == expected

    @pytest.mark.parametrize(
        "text",
        [
            "帳單結帳日\n2026/03/25",
            "帳單結帳日 20/05/15",
            "帳單結帳日 999/05/15",
            "帳單結帳日 2026/02/30",
            "帳單結帳日 2026/03/25suffix",
            "帳單結帳日 2026/03/25/1",
        ],
    )
    def test_rejects_unlabelled_out_of_range_or_partial_dates(self, text: str) -> None:
        assert parse_labelled_closing_date(text, "帳單結帳日") is None
