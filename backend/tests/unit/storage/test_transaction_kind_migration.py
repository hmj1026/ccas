"""Backfill transaction kinds from bank and transaction details, reversibly."""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from alembic import command
from ccas.storage.models import Base

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "e91a72c4d608"
_REVISION = "f21a8c4d9b73"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "transaction-kind.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _columns(db_path: Path, table: str) -> dict[str, Any]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"]: column for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_transaction_kind_migration_recovers_when_ddl_already_exists(
    alembic_scratch: tuple[Config, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        bill_table = Base.metadata.tables["bills"]
        bill_columns = {
            column["name"] for column in inspect(engine).get_columns("bills")
        }
        with engine.begin() as connection:
            bill_id = int(
                connection.execute(
                    bill_table.insert()
                    .values(
                        **{
                            name: value
                            for name, value in {
                                "bank_code": "CATHAY",
                                "billing_month": "2026-01",
                                "total_amount": 100,
                                "due_date": date(2026, 2, 1),
                                "due_date_estimated": False,
                                "is_paid": False,
                                "is_notified": False,
                                "file_path": None,
                            }.items()
                            if name in bill_columns
                        }
                    )
                    .returning(bill_table.c.id)
                ).scalar_one()
            )
            connection.execute(
                text(
                    "INSERT INTO transactions "
                    "(bill_id, trans_date, merchant, amount, currency, created_at) "
                    "VALUES (:bill_id, :trans_date, :merchant, :amount, :currency, "
                    ":created_at)"
                ),
                {
                    "bill_id": bill_id,
                    "trans_date": date(2026, 1, 1),
                    "merchant": "本行自動扣繳",
                    "amount": -100,
                    "currency": "TWD",
                    "created_at": datetime(2026, 1, 1),
                },
            )
            connection.execute(
                text(
                    "ALTER TABLE transactions ADD COLUMN kind VARCHAR(24) "
                    "NOT NULL DEFAULT 'spending' CONSTRAINT ck_transactions_kind "
                    "CHECK (kind IN ('spending', 'payment', 'installment_principal'))"
                )
            )
            assert {
                constraint["name"]
                for constraint in inspect(connection).get_check_constraints(
                    "transactions"
                )
            } >= {"ck_transactions_kind"}
    finally:
        engine.dispose()

    batch_alter_calls: list[str] = []
    original_batch_alter_table = Operations.batch_alter_table

    def track_batch_alter_table(
        operations: Operations, table_name: str, *args: Any, **kwargs: Any
    ) -> Any:
        batch_alter_calls.append(table_name)
        return original_batch_alter_table(operations, table_name, *args, **kwargs)

    monkeypatch.setattr(Operations, "batch_alter_table", track_batch_alter_table)
    command.upgrade(config, _REVISION)
    assert batch_alter_calls == []

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT kind FROM transactions")).scalar_one()
                == "payment"
            )
            assert {
                constraint["name"]
                for constraint in inspect(connection).get_check_constraints(
                    "transactions"
                )
            } >= {"ck_transactions_kind"}
    finally:
        engine.dispose()


def test_transaction_kind_migration_backfills_and_downgrades(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)

    bills = (
        ("CATHAY", "2026-01"),
        ("CTBC", "2026-02"),
        ("ESUN", "2026-03"),
    )
    rows = (
        ("CATHAY", "本行自動扣繳", -5968, "payment"),
        ("CATHAY", "帳單分期 04/12", 2774, "installment_principal"),
        ("CATHAY", "帳單分期轉出款 01/06", -30080, "installment_principal"),
        ("CATHAY", "商店甲", 156, "spending"),
        ("CTBC", "帳單分期本金", 6226, "installment_principal"),
        ("CTBC", "帳單分期利息", 150, "spending"),
        ("ESUN", "感謝您辦理本行自動轉帳繳款！", -1234, "payment"),
        ("ESUN", "商店乙", 500, "spending"),
    )
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        bill_table = Base.metadata.tables["bills"]
        bill_columns = {
            column["name"] for column in inspect(engine).get_columns("bills")
        }
        with engine.begin() as connection:
            bill_ids: dict[str, int] = {}
            for bank_code, billing_month in bills:
                result = connection.execute(
                    bill_table.insert()
                    .values(
                        **{
                            name: value
                            for name, value in {
                                "bank_code": bank_code,
                                "billing_month": billing_month,
                                "total_amount": 1000,
                                "due_date": date(2026, 4, 1),
                                "due_date_estimated": False,
                                "is_paid": False,
                                "is_notified": False,
                                "file_path": None,
                            }.items()
                            if name in bill_columns
                        }
                    )
                    .returning(bill_table.c.id)
                )
                bill_ids[bank_code] = int(result.scalar_one())

            for bank_code, merchant, amount, _ in rows:
                connection.execute(
                    text(
                        "INSERT INTO transactions "
                        "(bill_id, trans_date, merchant, amount, currency, created_at) "
                        "VALUES (:bill_id, :trans_date, :merchant, :amount, :currency, "
                        ":created_at)"
                    ),
                    {
                        "bill_id": bill_ids[bank_code],
                        "trans_date": date(2026, 3, 1),
                        "merchant": merchant,
                        "amount": amount,
                        "currency": "TWD",
                        "created_at": datetime(2026, 3, 1),
                    },
                )
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)
    columns = _columns(db_path, "transactions")
    assert columns["kind"]["nullable"] is False
    assert str(columns["kind"]["default"]).strip("'\"") == "spending"

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            classified = connection.execute(
                text(
                    "SELECT bills.bank_code, transactions.merchant, "
                    "transactions.amount, transactions.kind "
                    "FROM transactions JOIN bills ON transactions.bill_id = bills.id"
                )
            ).all()
            assert {
                (bank_code, merchant, amount, kind)
                for bank_code, merchant, amount, kind in classified
            } == set(rows)
            assert all(kind is not None for *_, kind in classified)
    finally:
        engine.dispose()

    command.downgrade(config, _OLD_HEAD)
    assert "kind" not in _columns(db_path, "transactions")
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT COUNT(*) FROM transactions")
            ).scalar_one() == len(rows)
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)
    assert "kind" in _columns(db_path, "transactions")
