"""Migration tests for bill_foreign_balances table."""

from __future__ import annotations

from collections.abc import Generator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from ccas.storage.models import Base

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "f21a8c4d9b73"
_REVISION = "a9c4e7f2b1d8"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "bill-foreign-balances.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _engine_with_fk(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}")

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


def test_bill_foreign_balances_migration_upgrade_constraints_cascade_and_downgrade(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)

    engine = _engine_with_fk(db_path)
    try:
        assert "bill_foreign_balances" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)

    engine = _engine_with_fk(db_path)
    try:
        inspector = inspect(engine)
        assert "bill_foreign_balances" in inspector.get_table_names()
        columns = {
            column["name"]: column
            for column in inspector.get_columns("bill_foreign_balances")
        }
        assert set(columns) == {
            "id",
            "bill_id",
            "currency",
            "total_amount",
            "min_payment",
        }
        assert columns["bill_id"]["nullable"] is False
        assert columns["currency"]["nullable"] is False
        assert columns["total_amount"]["nullable"] is False
        assert columns["min_payment"]["nullable"] is True
        assert {
            index["name"] for index in inspector.get_indexes("bill_foreign_balances")
        } >= {"ix_bill_foreign_balances_bill_id"}

        bill_table = Base.metadata.tables["bills"]
        with engine.begin() as conn:
            bill_id = int(
                conn.execute(
                    bill_table.insert()
                    .values(
                        bank_code="ESUN",
                        billing_month="2025-11",
                        total_amount=-63,
                        due_date=date(2025, 12, 7),
                        due_date_estimated=False,
                        is_paid=False,
                        is_notified=False,
                    )
                    .returning(bill_table.c.id)
                ).scalar_one()
            )
            conn.execute(
                text(
                    "INSERT INTO bill_foreign_balances "
                    "(bill_id, currency, total_amount, min_payment) "
                    "VALUES (:bill_id, :currency, :total_amount, :min_payment)"
                ),
                {
                    "bill_id": bill_id,
                    "currency": "USD",
                    "total_amount": "12.34",
                    "min_payment": "5.00",
                },
            )
            conn.execute(
                text(
                    "INSERT INTO bill_foreign_balances "
                    "(bill_id, currency, total_amount, min_payment) "
                    "VALUES (:bill_id, :currency, :total_amount, :min_payment)"
                ),
                {
                    "bill_id": bill_id,
                    "currency": "JPY",
                    "total_amount": "6000.00",
                    "min_payment": None,
                },
            )

        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT currency, total_amount, min_payment "
                    "FROM bill_foreign_balances ORDER BY currency"
                )
            ).all()
            assert rows == [
                ("JPY", "6000.00", None),
                ("USD", "12.34", "5.00"),
            ]
            assert Decimal(rows[1][1]) == Decimal("12.34")

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO bill_foreign_balances "
                        "(bill_id, currency, total_amount) "
                        "VALUES (:bill_id, 'USD', '99.99')"
                    ),
                    {"bill_id": bill_id},
                )

        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO bill_foreign_balances "
                        "(bill_id, currency, total_amount) "
                        "VALUES (:bill_id, 'TWD', '100.00')"
                    ),
                    {"bill_id": bill_id},
                )

        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM bills WHERE id = :bill_id"), {"bill_id": bill_id}
            )
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM bill_foreign_balances")
            ).scalar_one()
            assert remaining == 0
    finally:
        engine.dispose()

    command.downgrade(config, _OLD_HEAD)
    engine = _engine_with_fk(db_path)
    try:
        assert "bill_foreign_balances" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)
    engine = _engine_with_fk(db_path)
    try:
        assert "bill_foreign_balances" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
