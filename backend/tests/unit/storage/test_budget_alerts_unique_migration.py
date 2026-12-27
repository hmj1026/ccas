"""Tests for f8b2d4e6a9c1: budget_alerts unique index & duplicate cleanup."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_PREV_REV = "e5a1c8d3b9f2"
_THIS_REV = "f8b2d4e6a9c1"


def test_migration_deduplicates_existing_rows_and_enforces_uniqueness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "budget_alerts_unique.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        command.upgrade(config, _PREV_REV)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO budgets "
                    "(id, scope, amount_ntd, created_at, updated_at) "
                    "VALUES (1, 'monthly_total', 10000, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            # Duplicate (1, '2026-05', 80): id=2 is notified=1 and must survive,
            # and inherit the acknowledgement of id=1.
            conn.execute(
                text(
                    "INSERT INTO budget_alerts "
                    "(id, budget_id, period_year_month, threshold_breached_percent, "
                    "current_amount_ntd, triggered_at, notified, acknowledged_at) "
                    "VALUES (1, 1, '2026-05', 80, 8100, '2026-05-01 00:00:00', 0, "
                    "'2026-05-01 09:00:00'), "
                    "(2, 1, '2026-05', 80, 8200, '2026-05-01 01:00:00', 1, NULL), "
                    "(3, 1, '2026-05', 100, 10500, '2026-05-02 00:00:00', 0, NULL)"
                )
            )

        command.upgrade(config, _THIS_REV)

        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, threshold_breached_percent, notified, "
                    "acknowledged_at IS NOT NULL "
                    "FROM budget_alerts ORDER BY id"
                )
            ).all()
            assert rows == [(2, 80, 1, 1), (3, 100, 0, 0)]

            # Descending triggered_at index remains intact.
            desc_cols = conn.execute(
                text("PRAGMA index_xinfo('ix_budget_alerts_triggered_at_desc')")
            ).all()
            assert any(col[2] == "triggered_at" and col[3] == 1 for col in desc_cols)

        # Duplicate insert must now fail with IntegrityError.
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO budget_alerts "
                        "(budget_id, period_year_month, threshold_breached_percent, "
                        "current_amount_ntd, triggered_at, notified) VALUES "
                        "(1, '2026-05', 80, 8300, '2026-05-03 00:00:00', 0)"
                    )
                )

        # Downgrade drops the unique index cleanly.
        command.downgrade(config, _PREV_REV)
        with engine.begin() as conn:
            idx = conn.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'index' "
                    "AND name = 'uq_budget_alerts_budget_period_threshold'"
                )
            ).all()
            assert idx == []
    finally:
        engine.dispose()
        get_settings.cache_clear()  # type: ignore[attr-defined]
