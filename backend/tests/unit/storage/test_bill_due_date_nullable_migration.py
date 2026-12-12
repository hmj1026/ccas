"""Migration tests for a bill without a due date (``bills.due_date`` nullable)."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "a9c4e7f2b1d8"
_REVISION = "b8e5d2c41f07"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "bill-due-date-nullable.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _due_date_nullable(db_path: Path) -> bool:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        columns = {c["name"]: c for c in inspect(engine).get_columns("bills")}
        return bool(columns["due_date"]["nullable"])
    finally:
        engine.dispose()


def _query(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            return [tuple(row) for row in conn.execute(text(sql))]
    finally:
        engine.dispose()


def _execute(db_path: Path, sql: str) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(text(sql))
    finally:
        engine.dispose()


_BILL_INDEXES_SQL = (
    "SELECT name, sql FROM sqlite_master "
    "WHERE type = 'index' AND tbl_name = 'bills' AND sql IS NOT NULL ORDER BY name"
)


def test_due_date_becomes_nullable_and_downgrade_backfills(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)
    indexes_before = _query(db_path, _BILL_INDEXES_SQL)
    _execute(
        db_path,
        "INSERT INTO bills (id, bank_code, billing_month, total_amount, due_date, "
        "due_date_estimated, is_paid, is_notified, created_at) "
        "VALUES (1, 'CTBC', '2026-03', 100, '2026-04-15', 0, 0, 0, CURRENT_TIMESTAMP)",
    )
    _execute(
        db_path,
        "INSERT INTO transactions "
        "(bill_id, trans_date, merchant, amount, currency, kind, created_at) "
        "VALUES (1, '2026-03-02', '測試商店', 100, 'TWD', 'spending', "
        "CURRENT_TIMESTAMP)",
    )
    assert _due_date_nullable(db_path) is False

    command.upgrade(config, _REVISION)

    assert _due_date_nullable(db_path) is True
    assert _query(db_path, _BILL_INDEXES_SQL) == indexes_before
    _execute(
        db_path,
        "INSERT INTO bills (id, bank_code, billing_month, total_amount, due_date, "
        "due_date_estimated, is_paid, is_notified, created_at) "
        "VALUES (2, 'UBOT', '2026-02', 0, NULL, 0, 1, 0, CURRENT_TIMESTAMP)",
    )
    assert _query(db_path, "SELECT bill_id, merchant FROM transactions") == [
        (1, "測試商店")
    ]

    command.downgrade(config, _OLD_HEAD)

    assert _due_date_nullable(db_path) is False
    assert _query(db_path, _BILL_INDEXES_SQL) == indexes_before
    assert _query(db_path, "SELECT id, due_date, is_paid FROM bills ORDER BY id") == [
        (1, "2026-04-15", 0),
        (2, "2026-02-28", 1),
    ]
    assert _query(db_path, "SELECT bill_id FROM transactions") == [(1,)]

    command.upgrade(config, "head")
    assert _due_date_nullable(db_path) is True
