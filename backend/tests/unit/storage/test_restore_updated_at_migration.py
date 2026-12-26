"""Protect SQLite triggers and restore objects lost during batch migrations."""

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "c4f7a2e9d1b3"
_EXPECTED = {
    ("bank_login_credentials_updated_at_trigger", "bank_login_credentials"),
    ("bank_secret_candidates_updated_at_trigger", "bank_secret_candidates"),
    ("bank_secrets_updated_at_trigger", "bank_secrets"),
    ("bank_settings_updated_at_trigger", "bank_settings"),
    ("budgets_updated_at_trigger", "budgets"),
    ("classification_rules_updated_at_trigger", "classification_rules"),
    ("merchant_corrections_updated_at_trigger", "merchant_corrections"),
    ("pipeline_runs_updated_at_trigger", "pipeline_runs"),
    ("reminder_settings_updated_at_trigger", "reminder_settings"),
    ("transactions_updated_at_trigger", "transactions"),
}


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


def test_head_has_all_expected_triggers(alembic_scratch: tuple[Config, Path]) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, "head")
    actual = set(
        _query(
            db_path, "SELECT name, tbl_name FROM sqlite_master WHERE type = 'trigger'"
        )
    )
    assert actual == _EXPECTED, (
        "a migration rebuilt a table without recreating its trigger — "
        "recreate it in that migration"
    )
    # Every one is an updated_at trigger; without this guard clause it would
    # overwrite a timestamp the ORM set itself.
    unguarded = [
        name
        for name, sql in _query(
            db_path, "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        )
        if "WHEN NEW.updated_at = OLD.updated_at" not in str(sql)
    ]
    assert unguarded == []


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
