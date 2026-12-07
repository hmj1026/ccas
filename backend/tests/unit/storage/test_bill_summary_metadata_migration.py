"""Round-trip checks for nullable Bill summary metadata columns."""

from __future__ import annotations

from collections.abc import Generator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command
from ccas.storage.models import Base

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "c7e2a9d4b6f1"
_REVISION = "e91a72c4d608"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "bill-summary-metadata.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _columns(db_path: Path) -> dict[str, Any]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {
            column["name"]: column for column in inspect(engine).get_columns("bills")
        }
    finally:
        engine.dispose()


def test_bill_summary_metadata_migration_round_trips_existing_rows(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        bill_table = Base.metadata.tables["bills"]
        existing_columns = set(_columns(db_path))
        values: dict[str, object] = {
            "bank_code": "CTBC",
            "billing_month": "2026-03",
            "total_amount": 1234,
            "due_date": date(2026, 4, 15),
            "due_date_estimated": False,
            "is_paid": False,
            "is_notified": False,
            "file_path": None,
            "created_at": datetime(2026, 4, 1),
        }
        with engine.begin() as connection:
            connection.execute(
                bill_table.insert().values(
                    **{
                        name: value
                        for name, value in values.items()
                        if name in existing_columns
                    }
                )
            )
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)
    columns = _columns(db_path)
    for name in ("min_payment", "closing_date"):
        assert columns[name]["nullable"] is True
        assert columns[name]["default"] is None

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT min_payment, closing_date FROM bills")
            ).one() == (None, None)
    finally:
        engine.dispose()

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == _REVISION
            )
    finally:
        engine.dispose()

    command.downgrade(config, _OLD_HEAD)
    assert "min_payment" not in _columns(db_path)
    assert "closing_date" not in _columns(db_path)

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        unique_constraints = {
            constraint["name"]
            for constraint in inspector.get_unique_constraints("bills")
        }
        indexes = {index["name"] for index in inspector.get_indexes("bills")}
        assert "uq_bill_bank_month" in unique_constraints
        assert {
            "ix_bills_billing_month",
            "ix_bills_is_notified_false",
            "ix_bills_is_paid_false",
        } <= indexes
    finally:
        engine.dispose()

    command.upgrade(config, _REVISION)
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT min_payment, closing_date FROM bills")
            ).one() == (None, None)
    finally:
        engine.dispose()
