"""Enforce SQLite half-run resumability on Alembic migrations from c4f7a2e9d1b3.

SQLite DDL is not transactional: an upgrade or downgrade interrupted after
applying DDL leaves its tables/columns/triggers behind without stamping
``alembic_version``. Past fixes (``cbc1fa3``, ``e3076b1``) had to repair
migrations that crashed or skipped triggers when rerun after a partial run.

Historical revisions before ``c4f7a2e9d1b3`` are frozen in ``_LEGACY_REVISIONS``;
every revision from ``c4f7a2e9d1b3`` onward (and every newly added migration)
must survive both an upgrade rerun and a downgrade rerun with identical schema.
"""

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from alembic import command

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_ALEMBIC_INI = _BACKEND_ROOT / "alembic.ini"

# Frozen baseline of historical revisions predating half-run resumability.
# Never add new revisions here; guard new migrations with sa.inspect / IF [NOT] EXISTS.
_LEGACY_REVISIONS: frozenset[str] = frozenset(
    {
        "2b407df3b1b5",
        "08828cd4e8ca",
        "c3a1f5e8d9b2",
        "ca5a1f05744d",
        "11ca9b74b00c",
        "1334f4fe5f73",
        "066eb5d1c70c",
        "2570bbdebf54",
        "0a2c400f1179",
        "a4b8c2d6e0f1",
        "5f9d4a7b3c8e",
        "9b3e2c8a4f10",
        "ec74b5138c9f",
        "f3a9d8c1b2e4",
        "c1d2e3f4a5b6",
        "65070f49fd2d",
        "a344841591e6",
        "413739f494ff",
        "7f3ae66246a3",
        "b72e619af430",
        "d4e7f2a1b9c3",
        "a8c3f1d7e520",
        "076d4249c6f3",
        "c7e2a9d4b6f1",
        "e91a72c4d608",
        "f21a8c4d9b73",
        "a9c4e7f2b1d8",
        "b8e5d2c41f07",
    }
)


def _ordered_enforced_revisions() -> list[tuple[str, str, str]]:
    sd = ScriptDirectory.from_config(Config(str(_ALEMBIC_INI)))
    enforced: list[tuple[str, str, str]] = []
    for script in reversed(list(sd.walk_revisions())):
        if script.revision in _LEGACY_REVISIONS:
            continue
        down = script.down_revision
        assert isinstance(down, str), (
            f"enforced revision {script.revision} must have a single down_revision"
        )
        enforced.append((script.revision, down, Path(script.path).name))
    return enforced


def _schema_snapshot(db_path: Path) -> set[tuple[str, str, str, str]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT type, name, tbl_name, COALESCE(sql, '') "
                    "FROM sqlite_master "
                    "WHERE type IN ('table', 'index', 'trigger') "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            ).all()
            return {
                (str(r[0]), str(r[1]), str(r[2]), str(r[3]))
                for r in rows
                if str(r[1]) != "alembic_version"
            }
    finally:
        engine.dispose()


def _stamp_version(db_path: Path, version: str) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :v"),
                {"v": version},
            )
    finally:
        engine.dispose()


@pytest.fixture
def migration_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Config, Path]]:
    db_path = tmp_path / "resumable.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    from ccas.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    try:
        yield Config(str(_ALEMBIC_INI)), db_path
    finally:
        get_settings.cache_clear()  # type: ignore[attr-defined]


def test_legacy_revision_baseline_only_contains_existing_revisions() -> None:
    sd = ScriptDirectory.from_config(Config(str(_ALEMBIC_INI)))
    all_revs = {script.revision for script in sd.walk_revisions()}
    stale = _LEGACY_REVISIONS - all_revs
    assert stale == set(), f"stale entries in _LEGACY_REVISIONS: {sorted(stale)}"
    assert _ordered_enforced_revisions(), "expected at least one enforced revision"


@pytest.mark.parametrize(
    ("revision", "down_revision", "filename"),
    _ordered_enforced_revisions(),
    ids=lambda item: item if isinstance(item, str) else None,
)
def test_migration_survives_upgrade_and_downgrade_half_run(
    migration_db: tuple[Config, Path],
    revision: str,
    down_revision: str,
    filename: str,
) -> None:
    config, db_path = migration_db
    command.upgrade(config, down_revision)

    # 1. Clean upgrade, then simulate crash before stamping alembic_version and rerun.
    command.upgrade(config, revision)
    after_first_upgrade = _schema_snapshot(db_path)
    _stamp_version(db_path, down_revision)
    try:
        command.upgrade(config, revision)
    except Exception as exc:  # pragma: no cover - assertion path
        pytest.fail(
            f"{filename} ({revision}) failed when upgrade() was resumed after a "
            f"SQLite half-run. Guard DDL with sa.inspect(op.get_bind()) / "
            f"IF NOT EXISTS. Underlying error: {exc}"
        )
    assert _schema_snapshot(db_path) == after_first_upgrade, (
        f"{filename} ({revision}) produced a different schema after an upgrade rerun"
    )

    # 2. Clean downgrade, then simulate crash before stamping alembic_version and rerun.
    command.downgrade(config, down_revision)
    after_first_downgrade = _schema_snapshot(db_path)
    _stamp_version(db_path, revision)
    try:
        command.downgrade(config, down_revision)
    except Exception as exc:  # pragma: no cover - assertion path
        pytest.fail(
            f"{filename} ({revision}) failed when downgrade() was resumed after a "
            f"SQLite half-run. Guard DDL drops with sa.inspect(op.get_bind()) / "
            f"IF EXISTS. Underlying error: {exc}"
        )
    assert _schema_snapshot(db_path) == after_first_downgrade, (
        f"{filename} ({revision}) produced a different schema after a downgrade rerun"
    )


def test_partial_investment_ddl(migration_db: tuple[Config, Path]) -> None:
    config, db_path = migration_db
    previous, revision = "f8b2d4e6a9c1", "a7c3e9f1b5d2"
    command.upgrade(config, previous)
    baseline = _schema_snapshot(db_path)
    command.upgrade(config, revision)
    complete = _schema_snapshot(db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE investment_runs"))
            conn.execute(text("DROP TRIGGER investment_statements_updated_at_trigger"))
        _stamp_version(db_path, previous)
        command.upgrade(config, revision)
        assert _schema_snapshot(db_path) == complete
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE investment_runs"))
        command.downgrade(config, previous)
        assert _schema_snapshot(db_path) == baseline
    finally:
        engine.dispose()
