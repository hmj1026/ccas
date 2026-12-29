"""Protect SQLite triggers and restore objects lost during batch migrations."""

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "c4f7a2e9d1b3"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path]]:
    db_path = tmp_path / "restore.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    try:
        yield Config(str(_BACKEND_ROOT / "alembic.ini")), db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _query(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as connection:
            result = connection.execute(text(sql))
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _tables_with_updated_at(db_path: Path) -> set[str]:
    tables = [
        str(row[0])
        for row in _query(
            db_path,
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "AND name != 'alembic_version'",
        )
    ]
    result: set[str] = set()
    for table in tables:
        columns = {
            str(row[1]) for row in _query(db_path, f'PRAGMA table_info("{table}")')
        }
        if "updated_at" in columns:
            result.add(table)
    return result


def _find_updated_at_trigger_gaps(
    db_path: Path,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    expected = {
        (f"{table}_updated_at_trigger", table)
        for table in _tables_with_updated_at(db_path)
    }
    actual = {
        (str(name), str(tbl))
        for name, tbl in _query(
            db_path, "SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    unguarded = [
        str(name)
        for name, sql in _query(
            db_path, "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        )
        if "WHEN NEW.updated_at = OLD.updated_at" not in str(sql)
    ]
    return sorted(expected - actual), sorted(actual - expected), sorted(unguarded)


def test_head_has_all_expected_triggers(alembic_scratch: tuple[Config, Path]) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, "head")
    assert _tables_with_updated_at(db_path), (
        "expected at least one table with an updated_at column"
    )
    missing, unexpected, unguarded = _find_updated_at_trigger_gaps(db_path)
    assert not missing and not unexpected, (
        "every SQLite table with an updated_at column must have a guarded "
        "<table>_updated_at_trigger at Alembic head (add "
        "CREATE TRIGGER IF NOT EXISTS <table>_updated_at_trigger ... "
        "WHEN NEW.updated_at = OLD.updated_at in the migration that adds or "
        f"rebuilds the table); missing={missing}, unexpected={unexpected}"
    )
    # Every one is an updated_at trigger; without this guard clause it would
    # overwrite a timestamp the ORM set itself.
    assert unguarded == []


def test_detects_new_table_with_updated_at_missing_trigger(
    alembic_scratch: tuple[Config, Path],
) -> None:
    """Reproduce past mistake (88dd3e0): new table with updated_at omits trigger."""
    config, db_path = alembic_scratch
    command.upgrade(config, "head")
    _query(
        db_path,
        "CREATE TABLE example_new_table ("
        "id INTEGER PRIMARY KEY, bank_code VARCHAR(32) NOT NULL, "
        "updated_at DATETIME NOT NULL)",
    )
    missing, unexpected, _ = _find_updated_at_trigger_gaps(db_path)
    assert missing == [("example_new_table_updated_at_trigger", "example_new_table")]
    assert unexpected == []


def test_restored_triggers_refresh_timestamps_and_round_trip(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)
    names = ("transactions_updated_at_trigger", "budgets_updated_at_trigger")
    for name in names:
        _query(db_path, f"DROP TRIGGER IF EXISTS {name}")
    command.upgrade(config, "head")
    actual = {
        row[0]
        for row in _query(
            db_path, "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    assert set(names) <= actual
    _query(
        db_path,
        "INSERT INTO bills (id, bank_code, billing_month, total_amount, "
        "is_paid, is_notified, due_date_estimated, created_at) "
        "VALUES (1, 'CTBC', '2026-01', 100, 0, 0, 0, CURRENT_TIMESTAMP)",
    )
    _query(
        db_path,
        "INSERT INTO transactions (id, bill_id, trans_date, merchant, amount, "
        "currency, kind, created_at, updated_at) VALUES (1, 1, '2026-01-01', "
        "'shop', 100, 'TWD', 'spending', CURRENT_TIMESTAMP, '2000-01-01')",
    )
    _query(
        db_path,
        "INSERT INTO budgets (id, scope, amount_ntd, created_at, updated_at) "
        "VALUES (1, 'global', 100, CURRENT_TIMESTAMP, '2000-01-01')",
    )
    for table, column in (("transactions", "merchant"), ("budgets", "scope")):
        _query(db_path, f"UPDATE {table} SET {column} = 'changed' WHERE id = 1")
        assert _query(
            db_path, f"SELECT updated_at > '2000-01-01' FROM {table} WHERE id = 1"
        ) == [(1,)]
    command.downgrade(config, _OLD_HEAD)
    actual = {
        row[0]
        for row in _query(
            db_path, "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    assert not (set(names) & actual)
    command.upgrade(config, "head")
    actual = {
        row[0]
        for row in _query(
            db_path, "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    assert set(names) <= actual


def test_head_budget_alert_index_is_descending(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, "head")
    rows = _query(db_path, "PRAGMA index_xinfo('ix_budget_alerts_triggered_at_desc')")
    assert any(row[2] == "triggered_at" and row[3] == 1 for row in rows)


@pytest.mark.parametrize(
    ("table", "fields", "values"),
    [
        (
            "investment_statements",
            "source_code,broker_code,document_type,gmail_message_id,gmail_part_id",
            "'SRC','SEC','notice','msg','body'",
        ),
        (
            "investment_runs",
            "id,job_id,triggered_by,params,source_summary",
            "'run','job','manual','{}','[]'",
        ),
    ],
)
def test_investment_timestamp_refresh(
    alembic_scratch: tuple[Config, Path], table: str, fields: str, values: str
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, "head")
    _query(
        db_path,
        f"INSERT INTO {table} ({fields},created_at,updated_at) "
        f"VALUES ({values},CURRENT_TIMESTAMP,'2000-01-01')",
    )
    _query(db_path, f"UPDATE {table} SET status='failed'")
    assert _query(db_path, f"SELECT updated_at FROM {table}") != [("2000-01-01",)]
    _query(db_path, f"UPDATE {table} SET updated_at='2001-01-01'")
    assert _query(db_path, f"SELECT updated_at FROM {table}") == [("2001-01-01",)]
