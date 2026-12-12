"""Migration tests for merchant corrections and ``transactions.parsed_merchant``."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "b8e5d2c41f07"
_REVISION = "c4f7a2e9d1b3"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "merchant-corrections.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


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


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _transaction_columns(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {c["name"] for c in inspect(engine).get_columns("transactions")}
    finally:
        engine.dispose()


_TRANSACTION_TRIGGERS_SQL = (
    "SELECT name FROM sqlite_master "
    "WHERE type = 'trigger' AND tbl_name = 'transactions' ORDER BY name"
)


def _seed_bill_and_transactions(db_path: Path) -> None:
    _execute(
        db_path,
        "INSERT INTO bills (id, bank_code, billing_month, total_amount, due_date, "
        "due_date_estimated, is_paid, is_notified, created_at) "
        "VALUES (1, 'CTBC', '2026-03', 300, '2026-04-15', 0, 0, 0, CURRENT_TIMESTAMP)",
    )
    for txn_id, merchant in ((1, "測試殘字店"), (2, "另一家店")):
        _execute(
            db_path,
            "INSERT INTO transactions "
            "(id, bill_id, trans_date, merchant, amount, currency, kind, created_at) "
            f"VALUES ({txn_id}, 1, '2026-03-02', '{merchant}', 100, 'TWD', "
            "'spending', CURRENT_TIMESTAMP)",
        )


def test_upgrade_adds_table_and_column_and_downgrade_restores_merchant(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)
    _seed_bill_and_transactions(db_path)
    # A table rebuild drops triggers, so give transactions one to lose.
    _execute(
        db_path,
        "CREATE TRIGGER transactions_rebuild_canary AFTER UPDATE ON transactions "
        "BEGIN SELECT 1; END",
    )
    triggers_before = _query(db_path, _TRANSACTION_TRIGGERS_SQL)
    assert triggers_before

    command.upgrade(config, _REVISION)

    assert "merchant_corrections" in _tables(db_path)
    assert "parsed_merchant" in _transaction_columns(db_path)
    # Adding a nullable column must not rebuild transactions (which would drop
    # its updated_at trigger) and must leave existing rows uncorrected.
    assert _query(db_path, _TRANSACTION_TRIGGERS_SQL) == triggers_before
    assert _query(
        db_path, "SELECT id, merchant, parsed_merchant FROM transactions ORDER BY id"
    ) == [(1, "測試殘字店", None), (2, "另一家店", None)]

    _execute(
        db_path,
        "INSERT INTO merchant_corrections "
        "(bank_code, parsed_text, corrected_text, created_at, updated_at) "
        "VALUES ('CTBC', '測試殘字店', '測試商店', CURRENT_TIMESTAMP, "
        "CURRENT_TIMESTAMP)",
    )
    with pytest.raises(IntegrityError):
        _execute(
            db_path,
            "INSERT INTO merchant_corrections "
            "(bank_code, parsed_text, corrected_text, created_at, updated_at) "
            "VALUES ('CTBC', '測試殘字店', '別的商店', CURRENT_TIMESTAMP, "
            "CURRENT_TIMESTAMP)",
        )
    with pytest.raises(IntegrityError):
        _execute(
            db_path,
            "INSERT INTO merchant_corrections "
            "(bank_code, parsed_text, corrected_text, created_at, updated_at) "
            "VALUES ('CTBC', '同一段', '同一段', CURRENT_TIMESTAMP, "
            "CURRENT_TIMESTAMP)",
        )
    _execute(
        db_path,
        "UPDATE transactions SET merchant = '測試商店', "
        "parsed_merchant = '測試殘字店' WHERE id = 1",
    )

    command.downgrade(config, _OLD_HEAD)

    assert "merchant_corrections" not in _tables(db_path)
    assert "parsed_merchant" not in _transaction_columns(db_path)
    assert _query(db_path, _TRANSACTION_TRIGGERS_SQL) == triggers_before
    assert _query(db_path, "SELECT id, merchant FROM transactions ORDER BY id") == [
        (1, "測試殘字店"),
        (2, "另一家店"),
    ]

    command.upgrade(config, "head")
    assert "merchant_corrections" in _tables(db_path)
    assert "parsed_merchant" in _transaction_columns(db_path)


def test_upgrade_and_downgrade_finish_a_run_that_stopped_half_way(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _REVISION)
    # As after an upgrade that created the table and then stopped.
    _execute(db_path, "DROP TRIGGER merchant_corrections_updated_at_trigger")
    command.stamp(config, _OLD_HEAD)

    command.upgrade(config, _REVISION)

    assert _query(
        db_path,
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND tbl_name = 'merchant_corrections'",
    ) == [("merchant_corrections_updated_at_trigger",)]

    # As after a downgrade that dropped the column and then stopped.
    _execute(db_path, "ALTER TABLE transactions DROP COLUMN parsed_merchant")

    command.downgrade(config, _OLD_HEAD)

    assert "merchant_corrections" not in _tables(db_path)
