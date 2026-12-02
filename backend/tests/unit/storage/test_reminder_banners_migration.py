"""Round-trip checks for the reminder_banners table migration."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from alembic import command
from ccas.storage.models import Base

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "076d4249c6f3"
_REVISION = "c7e2a9d4b6f1"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path], None, None]:
    db_path = tmp_path / "reminder-banners.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _unique_constraints(db_path: Path) -> list[list[str]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return [
            list(uc["column_names"])
            for uc in inspect(engine).get_unique_constraints("reminder_banners")
        ]
    finally:
        engine.dispose()


def _schema(db_path: Path) -> dict[str, object]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        insp = inspect(engine)
        return {
            "nullable": {
                c["name"]: c["nullable"] for c in insp.get_columns("reminder_banners")
            },
            "fks": [
                (fk["constrained_columns"], fk["referred_table"])
                for fk in insp.get_foreign_keys("reminder_banners")
            ],
            "indexes": {ix["name"] for ix in insp.get_indexes("reminder_banners")},
        }
    finally:
        engine.dispose()


def test_schema_matches_model(alembic_scratch: tuple[Config, Path]) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _REVISION)

    schema = _schema(db_path)
    model = Base.metadata.tables["reminder_banners"]
    assert schema["nullable"] == {c.name: c.nullable for c in model.columns} | {
        "id": False
    }
    assert schema["fks"] == [(["bill_id"], "bills")]
    assert {ix.name for ix in model.indexes} <= schema["indexes"]  # type: ignore[operator]


def test_creates_reminder_banners_and_round_trips(
    alembic_scratch: tuple[Config, Path],
) -> None:
    config, db_path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)
    assert "reminder_banners" not in _tables(db_path)

    command.upgrade(config, _REVISION)
    assert "reminder_banners" in _tables(db_path)
    assert ["bill_id", "kind"] in _unique_constraints(db_path)

    command.downgrade(config, _OLD_HEAD)
    assert "reminder_banners" not in _tables(db_path)
    command.upgrade(config, "head")
    assert "reminder_banners" in _tables(db_path)
