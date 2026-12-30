"""Backfill and round-trip checks for staged_attachments.ignored_at."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_OLD_HEAD = "a7c3e9f1b5d2"
_REVISION = "b3d5f7a9c1e2"


@pytest.fixture
def alembic_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path]]:
    db_path = tmp_path / "ignored-at.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    config = Config(str(_BACKEND_ROOT / "alembic.ini"))
    try:
        yield config, db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def _column_names(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {c["name"] for c in inspect(engine).get_columns("staged_attachments")}
    finally:
        engine.dispose()


def _insert_attachment(db_path: Path, message_id: str, status: str) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO staged_attachments "
                    "(bank_code, gmail_message_id, gmail_attachment_id, "
                    "gmail_part_id, message_date, original_filename, status, "
                    "source_type, created_at) "
                    "VALUES ('CTBC', :mid, 'att', '1', '2026-05-01 00:00:00', "
                    "'s.pdf', :status, 'attachment', '2026-05-01 00:00:00')"
                ),
                {"mid": message_id, "status": status},
            )
    finally:
        engine.dispose()


def test_adds_ignored_at_rewrites_stale_retry_text_and_round_trips(alembic_scratch):
    config, path = alembic_scratch
    command.upgrade(config, _OLD_HEAD)
    _insert_attachment(path, "a", "fetch_credentials_missing")
    _insert_attachment(path, "b", "parse_failed")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE staged_attachments SET error_reason="
                "CASE WHEN gmail_message_id='a' THEN :old ELSE 'other' END"
            ),
            {
                "old": (
                    "fetch_credentials_missing: 請至「設定 → 登入憑證」頁面 "
                    "(/setup/login-credentials)設定 "
                    "FUBON_NATIONAL_ID 與 FUBON_ROC_BIRTHDAY；"
                    "設定完成後，下一次 Ingestion 會自動重試。"
                )
            },
        )
    command.upgrade(config, _REVISION)
    assert "ignored_at" in _column_names(path)
    with engine.connect() as conn:
        a, b = conn.execute(
            text(
                "SELECT error_reason, ignored_at FROM staged_attachments "
                "ORDER BY gmail_message_id"
            )
        ).all()
        assert a[0].endswith("FUBON_ROC_BIRTHDAY。") and "自動重試" not in a[0]
        assert b[0] == "other" and a[1] is b[1] is None
    engine.dispose()
    command.downgrade(config, _OLD_HEAD)
    assert "ignored_at" not in _column_names(path)
    command.upgrade(config, "head")
    assert "ignored_at" in _column_names(path)
