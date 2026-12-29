"""Unit tests for the encrypted bank credentials module (no HTTP).

Covers both credential families stored with the master.key Fernet:
``BankSecret`` (PDF passwords) and ``BankLoginCredential`` (web-banking
login values). Each test runs against in-memory SQLite and a tmp master key.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.config import Settings
from ccas.errors import DecryptError, IngestError
from ccas.storage import bank_credentials as bc
from ccas.storage.models import (
    BankLoginCredential,
    BankSecret,
    BankSecretCandidate,
    Base,
)
from ccas.storage.secrets import MasterKeyManager


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **envs: str) -> Settings:
    for key in list(os.environ):
        if key.startswith("PDF_PASSWORD_") or key.startswith("FUBON_"):
            monkeypatch.delenv(key)
    for key, value in envs.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MASTER_KEY_PATH", str(tmp_path / "master.key"))
    return Settings(_env_file=None)  # pyright: ignore[reportCallIssue]


# --- PDF passwords ---------------------------------------------------------


async def test_pdf_password_db_wins_over_env_and_is_stored_encrypted(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_CTBC="env-pw")

    code = await bc.store_pdf_password(session, settings, " ctbc ", "db-pw")

    assert code == "CTBC"
    row = await session.get(BankSecret, "CTBC")
    assert row is not None and "db-pw" not in row.encrypted_password
    assert await bc.resolve_pdf_password(session, settings, "ctbc") == "db-pw"


async def test_pdf_password_upsert_overwrites_existing_row(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path)
    await bc.store_pdf_password(session, settings, "CTBC", "first")
    await bc.store_pdf_password(session, settings, "CTBC", "second")

    assert await bc.resolve_pdf_password(session, settings, "CTBC") == "second"


async def test_pdf_password_falls_back_to_env_then_none(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_ESUN="env-pw")

    assert await bc.resolve_pdf_password(session, settings, "esun") == "env-pw"
    assert await bc.resolve_pdf_password(session, settings, "NOPE") is None


async def test_pdf_password_chain_puts_db_first_then_env_and_legacy(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(
        monkeypatch,
        tmp_path,
        PDF_PASSWORD_TAISHIN="env-pw",
        PDF_PASSWORD_TAISHIN_LEGACY_1="old-pw",
    )
    await bc.store_pdf_password(session, settings, "TAISHIN", "db-pw")

    assert await bc.resolve_pdf_passwords(session, settings, "TAISHIN") == (
        "db-pw",
        "env-pw",
        "old-pw",
    )


async def test_pdf_password_key_mismatch_raises_decrypt_error(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path)
    other = MasterKeyManager(tmp_path / "other.key")
    session.add(BankSecret(bank_code="CTBC", encrypted_password=other.encrypt("x")))
    await session.commit()

    with pytest.raises(DecryptError, match="master.key 與密文不匹配"):
        await bc.resolve_pdf_password(session, settings, "CTBC")


@pytest.mark.parametrize("code", ["", "a b", "中信", "X" * 33])
async def test_pdf_password_rejects_invalid_bank_code(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: str
) -> None:
    settings = _settings(monkeypatch, tmp_path)

    with pytest.raises(bc.InvalidBankCodeError):
        await bc.store_pdf_password(session, settings, code, "pw")


async def test_delete_pdf_password_reports_remaining_source(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_CTBC="env-pw")
    await bc.store_pdf_password(session, settings, "CTBC", "db-pw")
    await bc.store_pdf_password(session, settings, "ESUN", "db-pw")

    assert await bc.delete_pdf_password(session, settings, "ctbc") == ("CTBC", "env")
    assert await bc.delete_pdf_password(session, settings, "ESUN") == ("ESUN", "none")
    assert await session.get(BankSecret, "CTBC") is None


async def test_pdf_password_status_covers_configs_db_and_env_without_values(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(
        monkeypatch,
        tmp_path,
        PDF_PASSWORD_ESUN="env-pw",
        PDF_PASSWORD_ESUN_LEGACY_1="old",
    )
    await bc.store_pdf_password(session, settings, "CTBC", "db-pw")

    statuses = await bc.list_pdf_password_status(session, settings)

    by_code = {s.bank_code: s for s in statuses}
    assert set(by_code) == {"CTBC", "ESUN"}
    assert by_code["CTBC"].effective_source == "db"
    assert by_code["ESUN"].effective_source == "env"
    assert by_code["ESUN"].has_env and not by_code["ESUN"].has_db
    assert "db-pw" not in repr(statuses) and "env-pw" not in repr(statuses)


async def test_import_pdf_passwords_from_env_is_idempotent(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(
        monkeypatch, tmp_path, PDF_PASSWORD_CTBC="a", PDF_PASSWORD_ESUN="b"
    )
    await bc.store_pdf_password(session, settings, "CTBC", "db")

    first = await bc.import_pdf_passwords_from_env(session, settings)
    second = await bc.import_pdf_passwords_from_env(session, settings)

    assert first.imported == ("ESUN",) and first.skipped_already_in_db == 1
    assert second.imported == () and second.skipped_already_in_db == 2
    assert await bc.resolve_pdf_password(session, settings, "CTBC") == "db"
    assert await bc.resolve_pdf_password(session, settings, "ESUN") == "b"


# --- Multi-candidate PDF passwords -----------------------------------------


async def test_pdf_password_candidates_add_list_resolve_order_and_delete(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(
        monkeypatch,
        tmp_path,
        PDF_PASSWORD_SINOPAC="env-pw",
        PDF_PASSWORD_SINOPAC_LEGACY_1="legacy-pw",
    )
    await bc.store_pdf_password(session, settings, "SINOPAC", "db-primary")
    first = await bc.add_pdf_password_candidate(
        session, settings, " sinopac ", "extra-1", label="  證券對帳單  "
    )
    second = await bc.add_pdf_password_candidate(
        session, settings, "SINOPAC", "env-pw", label="X" * 80
    )

    assert first.bank_code == "SINOPAC"
    assert first.label == "證券對帳單"
    assert len(second.label) == 64
    assert "extra-1" not in repr(first)
    row = await session.get(BankSecretCandidate, first.id)
    assert row is not None and "extra-1" not in row.encrypted_password

    # Order: primary DB -> extra DB (id ASC) -> env primary & legacy, deduped.
    assert await bc.resolve_pdf_passwords(session, settings, "SINOPAC") == (
        "db-primary",
        "extra-1",
        "env-pw",
        "legacy-pw",
    )

    statuses = await bc.list_pdf_password_status(session, settings)
    by_code = {s.bank_code: s for s in statuses}
    assert by_code["SINOPAC"].has_db is True
    assert by_code["SINOPAC"].effective_source == "db"
    assert [c.id for c in by_code["SINOPAC"].extra_candidates] == [first.id, second.id]
    assert "extra-1" not in repr(statuses)

    # Wrong bank_code cannot delete another bank's candidate.
    assert await bc.delete_pdf_password_candidate(session, "CTBC", first.id) is False
    assert await bc.delete_pdf_password_candidate(session, "sinopac", first.id) is True
    assert await bc.delete_pdf_password_candidate(session, "SINOPAC", first.id) is False
    assert await bc.resolve_pdf_passwords(session, settings, "SINOPAC") == (
        "db-primary",
        "env-pw",
        "legacy-pw",
    )


async def test_pdf_password_extra_candidate_precedes_env_when_no_primary_db(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_ESUN="env-pw")
    await bc.add_pdf_password_candidate(
        session, settings, "ESUN", "extra-only", label="券商"
    )

    assert await bc.resolve_pdf_passwords(session, settings, "ESUN") == (
        "extra-only",
        "env-pw",
    )

    statuses = await bc.list_pdf_password_status(session, settings)
    by_code = {s.bank_code: s for s in statuses}
    assert by_code["ESUN"].has_db is False
    assert by_code["ESUN"].has_env is True
    assert by_code["ESUN"].effective_source == "db"


async def test_pdf_password_extra_only_bank_included_in_status_and_resolve_all(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_CTBC="env-ctbc")
    await bc.add_pdf_password_candidate(
        session, settings, "BROKER", "broker-pw", label="證券"
    )
    await bc.store_pdf_password(session, settings, "UBOT", "ubot-db")

    statuses = await bc.list_pdf_password_status(session, settings)
    by_code = {s.bank_code: s for s in statuses}
    assert set(by_code) == {"BROKER", "CTBC", "UBOT"}
    assert by_code["BROKER"].has_db is False
    assert by_code["BROKER"].has_env is False
    assert by_code["BROKER"].effective_source == "db"

    all_passwords = await bc.resolve_all_pdf_passwords(session, settings)
    assert all_passwords == [
        ("BROKER", ("broker-pw",)),
        ("CTBC", ("env-ctbc",)),
        ("UBOT", ("ubot-db",)),
    ]


async def test_pdf_password_candidate_key_mismatch_raises_decrypt_error(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path)
    other = MasterKeyManager(tmp_path / "other.key")
    session.add(
        BankSecretCandidate(
            bank_code="CTBC",
            label="old",
            encrypted_password=other.encrypt("secret"),
        )
    )
    await session.commit()

    with pytest.raises(DecryptError, match="master.key 與密文不匹配"):
        await bc.resolve_pdf_passwords(session, settings, "CTBC")


@pytest.mark.parametrize("code", ["", "bad code", "X" * 33])
async def test_pdf_password_candidate_rejects_invalid_bank_code(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: str
) -> None:
    settings = _settings(monkeypatch, tmp_path)

    with pytest.raises(bc.InvalidBankCodeError):
        await bc.add_pdf_password_candidate(session, settings, code, "pw")
    with pytest.raises(bc.InvalidBankCodeError):
        await bc.delete_pdf_password_candidate(session, code, 1)


async def test_delete_primary_pdf_password_stays_db_when_candidate_exists(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_CTBC="env-pw")
    await bc.store_pdf_password(session, settings, "CTBC", "primary-pw")
    await bc.add_pdf_password_candidate(
        session, settings, "CTBC", "backup-pw", label="備用"
    )

    assert await bc.delete_pdf_password(session, settings, "CTBC") == ("CTBC", "db")
    statuses = await bc.list_pdf_password_status(session, settings)
    by_code = {s.bank_code: s for s in statuses}
    assert by_code["CTBC"].has_db is False
    assert by_code["CTBC"].has_env is True
    assert by_code["CTBC"].effective_source == "db"


# --- Login credentials -----------------------------------------------------


async def test_login_credential_db_wins_over_env(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, FUBON_NATIONAL_ID="env-id")

    assert (
        await bc.resolve_login_credential(session, settings, "fubon", "national_id")
        == "env-id"
    )
    key = await bc.store_login_credential(
        session, settings, " fubon ", "national_id", "db-id"
    )

    assert key == ("FUBON", "NATIONAL_ID")
    row = await session.get(BankLoginCredential, ("FUBON", "NATIONAL_ID"))
    assert row is not None and "db-id" not in row.encrypted_value
    assert (
        await bc.resolve_login_credential(session, settings, "FUBON", "NATIONAL_ID")
        == "db-id"
    )


async def test_login_credential_empty_env_is_none(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, FUBON_ROC_BIRTHDAY="")

    assert (
        await bc.resolve_login_credential(session, settings, "FUBON", "ROC_BIRTHDAY")
        is None
    )


async def test_login_credential_key_mismatch_raises_ingest_error(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path)
    other = MasterKeyManager(tmp_path / "other.key")
    session.add(
        BankLoginCredential(
            bank_code="FUBON",
            credential_key="NATIONAL_ID",
            encrypted_value=other.encrypt("x"),
        )
    )
    await session.commit()

    with pytest.raises(IngestError, match="master.key 與密文不匹配"):
        await bc.resolve_login_credential(session, settings, "FUBON", "NATIONAL_ID")


@pytest.mark.parametrize(
    ("bank", "key"), [("", "NATIONAL_ID"), ("FUBON", " "), ("FUBON", "PIN")]
)
async def test_store_login_credential_rejects_empty_or_unknown(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bank: str,
    key: str,
) -> None:
    settings = _settings(monkeypatch, tmp_path)

    with pytest.raises(bc.InvalidLoginCredentialError):
        await bc.store_login_credential(session, settings, bank, key, "v")


async def test_delete_login_credential_reports_remaining_source(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, FUBON_NATIONAL_ID="env-id")
    await bc.store_login_credential(session, settings, "FUBON", "NATIONAL_ID", "x")
    await bc.store_login_credential(session, settings, "FUBON", "ROC_BIRTHDAY", "y")

    assert await bc.delete_login_credential(
        session, settings, "fubon", "national_id"
    ) == ("FUBON", "NATIONAL_ID", "env")
    assert await bc.delete_login_credential(
        session, settings, "FUBON", "ROC_BIRTHDAY"
    ) == ("FUBON", "ROC_BIRTHDAY", "none")


async def test_login_credential_status_and_import(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, FUBON_NATIONAL_ID="env-id")

    before = {
        (s.bank_code, s.credential_key): s.effective_source
        for s in await bc.list_login_credential_status(session, settings)
    }
    report = await bc.import_login_credentials_from_env(session, settings)
    after = {
        (s.bank_code, s.credential_key): s.effective_source
        for s in await bc.list_login_credential_status(session, settings)
    }

    assert before == {
        ("FUBON", "NATIONAL_ID"): "env",
        ("FUBON", "ROC_BIRTHDAY"): "none",
    }
    assert report.imported == ("FUBON_NATIONAL_ID",)
    assert report.skipped_already_in_db == 0
    assert after[("FUBON", "NATIONAL_ID")] == "db"
    again = await bc.import_login_credentials_from_env(session, settings)
    assert again.imported == () and again.skipped_already_in_db == 1


async def test_resolve_all_pdf_passwords_batches_db_queries(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sqlalchemy import event

    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_UBOT="env-ubot")
    for code in ("CTBC", "ESUN", "FUBON"):
        await bc.store_pdf_password(session, settings, code, f"pw-{code}")
        await bc.add_pdf_password_candidate(
            session, settings, code, f"extra-{code}", label="alt"
        )

    queries: list[str] = []
    sync_engine = session.bind.sync_engine  # type: ignore[union-attr]

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _count(_conn, _cursor, statement, *_args):
        queries.append(statement)

    try:
        resolved = await bc.resolve_all_pdf_passwords(session, settings)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count)

    assert len(queries) == 2
    assert resolved == [
        ("CTBC", ("pw-CTBC", "extra-CTBC")),
        ("ESUN", ("pw-ESUN", "extra-ESUN")),
        ("FUBON", ("pw-FUBON", "extra-FUBON")),
        ("UBOT", ("env-ubot",)),
    ]


async def test_list_pdf_password_status_includes_extra_codes_with_none_source(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path, PDF_PASSWORD_ESUN="env-pw")
    await bc.store_pdf_password(session, settings, "CTBC", "db-pw")

    statuses = await bc.list_pdf_password_status(
        session,
        settings,
        extra_codes=(" yuanta_sec ", "YUANTA_SEC", "CTBC", "ESUN"),
    )

    by_code = {s.bank_code: s for s in statuses}
    assert [s.bank_code for s in statuses] == ["CTBC", "ESUN", "YUANTA_SEC"]
    assert by_code["YUANTA_SEC"].has_db is False
    assert by_code["YUANTA_SEC"].has_env is False
    assert by_code["YUANTA_SEC"].effective_source == "none"
    assert by_code["YUANTA_SEC"].extra_candidates == ()
    assert by_code["CTBC"].effective_source == "db"
    assert by_code["ESUN"].effective_source == "env"


async def test_list_pdf_password_status_rejects_invalid_extra_code(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings(monkeypatch, tmp_path)

    with pytest.raises(bc.InvalidBankCodeError):
        await bc.list_pdf_password_status(session, settings, extra_codes=("BAD.CODE",))
