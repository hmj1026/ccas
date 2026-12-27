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


def test_resolve_year() -> None:
    cases = (
        (12, 1, 2025),  # December on a January statement: previous year
        (2, 1, 2025),  # any month after the billing month rolls back
        (1, 1, 2026),  # the billing month itself stays
        (3, 12, 2026),
        (12, 0, 2026),  # billing month unknown: never shift
    )
    for month, billing_month, expected in cases:
        assert resolve_year(month, 2026, billing_month) == expected, (
            f"case month={month}, billing_month={billing_month}"
        )


def test_to_ad_year() -> None:
    for year, expected in ((114, 2025), (99, 2010), (2025, 2025), (199, 2110)):
        assert to_ad_year(year) == expected, f"year={year}"


def test_parse_mmdd() -> None:
    assert parse_mmdd("12/31", 2026, 1) == date(2025, 12, 31)
    assert parse_mmdd("1/5", 2026, 1) is None
    assert parse_mmdd(" 01/05", 2026, 1) is None
    with pytest.raises(ValueError):
        parse_mmdd("02/29", 2026, 3)


def test_parse_mmdd_loose() -> None:
    assert parse_mmdd_loose("12/5", 2026, 2) == date(2025, 12, 5)
    for raw in ("2/29", "x/1", "1/2/3", ""):
        assert parse_mmdd_loose(raw, 2026, 3) is None, f"raw={raw!r}"


def test_parse_mmdd_on_or_before() -> None:
    valid_cases = (
        ("12/19", date(2031, 12, 19), date(2031, 12, 19)),  # the day itself
        ("12/20", date(2031, 12, 19), date(2030, 12, 20)),  # a day later
        ("11/5", date(2031, 12, 19), date(2031, 11, 5)),
        ("12/25", date(2032, 1, 19), date(2031, 12, 25)),
        ("02/29", date(2032, 3, 19), date(2032, 2, 29)),
    )
    for raw, latest, expected in valid_cases:
        assert parse_mmdd_on_or_before(raw, latest) == expected, (
            f"case raw={raw!r}, latest={latest}"
        )

    for raw in ("02/29", "13/1", "x/1", "1/2/3", ""):
        assert parse_mmdd_on_or_before(raw, date(2031, 12, 19)) is None, f"raw={raw!r}"


def test_parse_slash_date() -> None:
    valid_cases = (
        ("12/25", date(2025, 12, 25)),
        ("2026/12/25", date(2026, 12, 25)),  # explicit year never shifts
        ("114/02/28", date(2025, 2, 28)),
    )
    for raw, expected in valid_cases:
        assert parse_slash_date(raw, 2026, 1) == expected, f"raw={raw!r}"

    for raw in ("02/30", "a/b", "2026", "1/2/3/4", "114/13/1"):
        assert parse_slash_date(raw, 2026, 3) is None, f"raw={raw!r}"


def test_parse_full_date_token() -> None:
    assert parse_full_date_token("116/06/14") == date(2027, 6, 14)
    for raw in ("000/06/14", "999/06/14", "116/02/30"):
        assert parse_full_date_token(raw) is None, f"raw={raw!r}"


def test_parse_labelled_closing_date() -> None:
    valid_cases = (
        ("帳單結帳日 115/05/15", date(2026, 5, 15)),
        ("結帳日: 99/03/25", date(2010, 3, 25)),
        ("帳單結帳日2026/03/25", date(2026, 3, 25)),
    )
    for text, expected in valid_cases:
        assert parse_labelled_closing_date(text, "結帳日") == expected, f"text={text!r}"

    invalid_cases = (
        "帳單結帳日\n2026/03/25",
        "帳單結帳日 20/05/15",
        "帳單結帳日 999/05/15",
        "帳單結帳日 2026/02/30",
        "帳單結帳日 2026/03/25suffix",
        "帳單結帳日 2026/03/25/1",
    )
    for text in invalid_cases:
        assert parse_labelled_closing_date(text, "帳單結帳日") is None, f"text={text!r}"
