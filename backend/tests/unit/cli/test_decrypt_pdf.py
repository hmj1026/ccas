"""Unit tests for controlled external PDF decryption helper and CLI command."""

from __future__ import annotations

import asyncio
import json
import logging
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest
from click.testing import CliRunner
from fpdf import FPDF
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.cli import cli
from ccas.config import Settings, get_settings
from ccas.decryptor.external import decrypt_external_pdf
from ccas.storage import bank_credentials as bc
from ccas.storage.models import BankConfig, Base
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import (
    is_plaintext_statement_pdf,
    read_statement_pdf,
)


def _build_pdf_bytes(text: str = "Hello Broker Statement") -> bytes:
    """Create a valid single-page PDF containing searchable ASCII text."""
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, text=text)
    return bytes(pdf.output())


def _write_pdf(
    path: Path, *, text: str = "Broker 2026-12", password: str | None = None
) -> Path:
    raw = _build_pdf_bytes(text)
    with pikepdf.open(BytesIO(raw)) as doc:
        if password is not None:
            doc.save(
                path,
                encryption=pikepdf.Encryption(user=password, owner=password, R=6),
            )
        else:
            doc.save(path)
    return path


def _configure_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_path: Path,
) -> Settings:
    get_settings.cache_clear()
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("MASTER_KEY_PATH", str(tmp_path / "secrets" / "master.key"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("API_TOKEN", "test")
    # Clear any leaked PDF_PASSWORD_* from developer .env.
    leaked_keys = [k for k in get_settings()._env_map if k.startswith("PDF_PASSWORD_")]
    for key in leaked_keys:
        monkeypatch.setenv(key, "")
    get_settings.cache_clear()
    return get_settings()


async def _seed_db(
    db_path: Path,
    settings: Settings,
    *,
    primaries: dict[str, str] | None = None,
    candidates: list[tuple[str, str, str]] | None = None,
    rules: dict[str, str] | None = None,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        for code, rule in (rules or {}).items():
            session.add(
                BankConfig(
                    bank_code=code,
                    bank_name=f"{code} Bank",
                    gmail_filter=f"from:{code.lower()}@example.com",
                    pdf_password_rule=rule,
                )
            )
        await session.commit()
        for code, pw in (primaries or {}).items():
            await bc.store_pdf_password(session, settings, code, pw)
        for code, pw, label in candidates or []:
            await bc.add_pdf_password_candidate(
                session, settings, code, pw, label=label
            )
    await engine.dispose()


def _reset_db_caches() -> None:
    from ccas.storage.database import get_engine, get_session_factory

    get_engine.cache_clear()
    get_session_factory.cache_clear()
    get_settings.cache_clear()


class TestExternalDecryptHelper:
    def test_missing_file_raises_file_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            decrypt_external_pdf(
                tmp_path / "does-not-exist.pdf",
                [("CTBC", ("secret",))],
            )

    def test_already_unencrypted_pdf_succeeds_without_trying_candidates(
        self, tmp_path: Path
    ) -> None:
        pdf_path = _write_pdf(tmp_path / "plain.pdf", text="No Lock", password=None)
        result = decrypt_external_pdf(
            pdf_path,
            [("CTBC", ("should-not-be-used",))],
            extract_text=True,
        )
        assert result.unlocked is True
        assert result.already_unencrypted is True
        assert result.matched_bank_code is None
        assert result.candidate_index is None
        assert result.page_count == 1
        assert result.tried_banks == ()
        assert result.tried_count == 0
        assert result.text is not None and "No Lock" in result.text
        assert "should-not-be-used" not in repr(result)


class TestDecryptPdfCli:
    def test_requires_bank_code_or_all_stored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "ccas.db"
        _configure_env(monkeypatch, tmp_path, db_path)
        pdf_path = _write_pdf(tmp_path / "broker.pdf", password="pw")

        result = CliRunner().invoke(cli, ["decrypt-pdf", str(pdf_path)])

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["code"] == "invalid_argument"
        _reset_db_caches()

    def test_unlocks_with_bank_primary_and_never_leaks_password(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        primary_pw = "ctbc-test-pw"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"CTBC": primary_pw}))
        pdf_path = _write_pdf(tmp_path / "ctbc.pdf", password=primary_pw)

        with caplog.at_level(logging.DEBUG):
            result = CliRunner().invoke(
                cli,
                ["decrypt-pdf", str(pdf_path), "--bank-code", "ctbc"],
            )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["unlocked"] is True
        assert payload["already_unencrypted"] is False
        assert payload["matched_bank_code"] == "CTBC"
        assert payload["candidate_index"] == 0
        assert payload["page_count"] == 1
        assert payload["tried_banks"] == ["CTBC"]
        assert payload["tried_count"] == 1
        assert primary_pw not in result.output
        assert primary_pw not in caplog.text
        _reset_db_caches()

    def test_unlocks_with_extra_db_candidate_and_extracts_text_in_memory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        primary_pw = "PRIMARY-PW-00"
        broker_pw = "BROKER-EXTRA-PW-42"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(
            _seed_db(
                db_path,
                settings,
                primaries={"SINOPAC": primary_pw},
                candidates=[("SINOPAC", broker_pw, "證券對帳單")],
            )
        )
        pdf_path = _write_pdf(
            tmp_path / "broker.pdf",
            text="SINOPAC Securities 2026-12",
            password=broker_pw,
        )

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--bank-code", "SINOPAC", "--text"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["unlocked"] is True
        assert payload["matched_bank_code"] == "SINOPAC"
        assert payload["candidate_index"] == 1
        assert payload["tried_count"] == 2
        assert "SINOPAC Securities 2026-12" in payload["text"]
        # Original file remains encrypted and no plaintext PDF artifacts were written.
        with pytest.raises(pikepdf.PasswordError):
            with pikepdf.open(pdf_path):
                pass
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            ["broker.pdf", "ccas.db", "secrets"]
        )
        assert primary_pw not in result.output
        assert broker_pw not in result.output
        _reset_db_caches()

    def test_all_stored_cross_bank_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        esun_pw = "ESUN-PW-77"
        ctbc_pw = "CTBC-PW-88"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(
            _seed_db(
                db_path,
                settings,
                primaries={"CTBC": ctbc_pw, "ESUN": esun_pw},
            )
        )
        pdf_path = _write_pdf(tmp_path / "unknown.pdf", password=esun_pw)

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--all-stored"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["unlocked"] is True
        assert payload["matched_bank_code"] == "ESUN"
        assert payload["candidate_index"] == 0
        assert payload["tried_banks"] == ["CTBC", "ESUN"]
        assert payload["tried_count"] == 2
        assert ctbc_pw not in result.output
        assert esun_pw not in result.output
        _reset_db_caches()

    def test_output_writes_fernet_ciphertext_not_plaintext_pdf(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "OUTPUT-SECRET-55"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"FUBON": secret}))
        pdf_path = _write_pdf(
            tmp_path / "fubon.pdf", text="Encrypted At Rest", password=secret
        )
        output_path = tmp_path / "out" / "fubon.pdf.enc"

        result = CliRunner().invoke(
            cli,
            [
                "decrypt-pdf",
                str(pdf_path),
                "--bank-code",
                "FUBON",
                "--output",
                str(output_path),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["unlocked"] is True
        assert payload["output_path"] == str(output_path)
        assert payload["output_encrypted"] is True
        raw_output = output_path.read_bytes()
        assert not is_plaintext_statement_pdf(raw_output)
        assert not raw_output.startswith(b"%PDF-")
        decrypted_bytes = read_statement_pdf(
            output_path, MasterKeyManager(tmp_path / "secrets" / "master.key")
        )
        assert decrypted_bytes.startswith(b"%PDF-")
        with pikepdf.open(BytesIO(decrypted_bytes)) as doc:
            assert len(doc.pages) == 1
        assert secret not in result.output
        _reset_db_caches()

    def test_wrong_password_exits_1_with_password_rule_hint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        wrong_pw = "WRONG-DB-SECRET-11"
        actual_pw = "ACTUAL-PDF-SECRET-22"
        rule_hint = "身分證字號後 2 碼 + 生日 MMDD"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(
            _seed_db(
                db_path,
                settings,
                primaries={"TAISHIN": wrong_pw},
                rules={"TAISHIN": rule_hint},
            )
        )
        pdf_path = _write_pdf(tmp_path / "taishin.pdf", password=actual_pw)

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--bank-code", "TAISHIN"],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["unlocked"] is False
        assert payload["already_unencrypted"] is False
        assert payload["matched_bank_code"] is None
        assert payload["candidate_index"] is None
        assert payload["tried_banks"] == ["TAISHIN"]
        assert payload["tried_count"] == 1
        assert payload["password_rule_hint"] == rule_hint
        assert wrong_pw not in result.output
        assert actual_pw not in result.output
        _reset_db_caches()

    def test_missing_file_returns_nonzero_clean_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "ccas.db"
        _configure_env(monkeypatch, tmp_path, db_path)

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(tmp_path / "missing.pdf"), "--all-stored"],
        )

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["code"] == "file_not_found"
        _reset_db_caches()

    def test_text_redacts_pan_and_credentials(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pw = "REDACT-PW-12"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"CTBC": pw}))
        pdf_path = _write_pdf(
            tmp_path / "pan.pdf",
            text="Card 4111-1111-1111-1111 password=topsecret",
            password=pw,
        )

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--bank-code", "CTBC", "--text"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert "4111-1111-1111-1111" not in payload["text"]
        assert "topsecret" not in payload["text"]
        assert "[REDACTED_PAN]" in payload["text"]
        assert "[REDACTED_CREDENTIAL]" in payload["text"]
        _reset_db_caches()

    def test_output_refuses_overwrite_without_flag_and_allows_with_flag(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pw = "OVERWRITE-PW-13"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"CTBC": pw}))
        pdf_path = _write_pdf(tmp_path / "src.pdf", text="Fresh", password=pw)
        output_path = tmp_path / "existing.pdf.enc"
        output_path.write_bytes(b"original-bytes")

        refused = CliRunner().invoke(
            cli,
            [
                "decrypt-pdf",
                str(pdf_path),
                "--bank-code",
                "CTBC",
                "--output",
                str(output_path),
            ],
        )
        assert refused.exit_code == 2
        assert json.loads(refused.stdout)["code"] == "output_exists"
        assert output_path.read_bytes() == b"original-bytes"

        allowed = CliRunner().invoke(
            cli,
            [
                "decrypt-pdf",
                str(pdf_path),
                "--bank-code",
                "CTBC",
                "--output",
                str(output_path),
                "--overwrite",
            ],
        )
        assert allowed.exit_code == 0, allowed.output
        assert output_path.read_bytes() != b"original-bytes"
        decrypted_bytes = read_statement_pdf(
            output_path, MasterKeyManager(tmp_path / "secrets" / "master.key")
        )
        assert decrypted_bytes.startswith(b"%PDF-")
        _reset_db_caches()

    def test_output_refuses_master_key_directory_and_protected_files(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pw = "PROTECT-PW-14"
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        db_path = tmp_path / "ccas.db"
        token_path = tmp_path / "token.json"
        creds_path = tmp_path / "credentials.json"
        get_settings.cache_clear()
        monkeypatch.setenv("MASTER_KEY_PATH", str(secrets_dir / "master.key"))
        monkeypatch.setenv("GMAIL_TOKEN_PATH", str(token_path))
        monkeypatch.setenv("GMAIL_CREDENTIALS_PATH", str(creds_path))
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
        monkeypatch.setenv("API_TOKEN", "test")
        get_settings.cache_clear()
        settings = get_settings()
        asyncio.run(_seed_db(db_path, settings, primaries={"CTBC": pw}))
        pdf_path = _write_pdf(tmp_path / "src.pdf", password=pw)

        for target in (
            secrets_dir / "sneaky.enc",
            secrets_dir / "master.key",
            token_path,
            creds_path,
            db_path,
        ):
            res = CliRunner().invoke(
                cli,
                [
                    "decrypt-pdf",
                    str(pdf_path),
                    "--bank-code",
                    "CTBC",
                    "--output",
                    str(target),
                    "--overwrite",
                ],
            )
            assert res.exit_code == 2, f"Expected refusal for {target}: {res.output}"
            assert json.loads(res.stdout)["code"] == "invalid_output_path"
        assert not (secrets_dir / "sneaky.enc").exists()
        _reset_db_caches()

    def test_omits_sensitive_password_rule_hint_with_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(
            _seed_db(
                db_path,
                settings,
                primaries={"TAISHIN": "wrong-pw"},
                rules={"TAISHIN": "password=do-not-leak-hint"},
            )
        )
        pdf_path = _write_pdf(tmp_path / "taishin.pdf", password="actual-pw")

        with caplog.at_level(logging.WARNING):
            result = CliRunner().invoke(
                cli,
                ["decrypt-pdf", str(pdf_path), "--bank-code", "TAISHIN"],
            )

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert "password_rule_hint" not in payload
        assert "do-not-leak-hint" not in result.output
        assert "do-not-leak-hint" not in caplog.text
        assert any("password_rule_hint" in rec.message for rec in caplog.records)
        _reset_db_caches()

    def test_text_masks_own_other_passwords_ids_and_cjk_adjacent_pan(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        own_pw = "OWN-PDF-PW-12"
        other_pw = "OTHER-BANK-PW-99"
        broker_pw = "BROKER-PW-77"
        nid = "A123456789"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        monkeypatch.setenv("PDF_PASSWORD_LEGONLY_LEGACY_1", "LEG-ONLY-PW-66")
        get_settings.cache_clear()
        settings = get_settings()
        asyncio.run(
            _seed_db(
                db_path,
                settings,
                primaries={"CTBC": own_pw, "ESUN": other_pw, "YUANTA_SEC": broker_pw},
            )
        )
        pdf_path = _write_pdf(
            tmp_path / "masked.pdf",
            text=(
                f"own={own_pw.lower()} other={other_pw} broker={broker_pw} "
                f"leg=leg-only-pw-66 id=x{nid.lower()}y"
            ),
            password=own_pw,
        )

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--bank-code", "CTBC", "--text"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        text = payload["text"]
        for leaked in (own_pw, other_pw, broker_pw, "LEG-ONLY-PW-66", nid):
            assert leaked.lower() not in text.lower()
        assert "[REDACTED_SECRET]" in text
        assert "[REDACTED_ID]" in text
        _reset_db_caches()

    def test_unencrypted_pdf_text_masks_stored_passwords_and_ids(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stored_pw = "STORED-SECRET-44"
        nid = "B987654321"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"ESUN": stored_pw}))
        pdf_path = _write_pdf(
            tmp_path / "plain_secret.pdf",
            text=f"pw={stored_pw} id={nid}",
            password=None,
        )

        result = CliRunner().invoke(
            cli,
            ["decrypt-pdf", str(pdf_path), "--all-stored", "--text"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert stored_pw not in payload["text"]
        assert nid not in payload["text"]
        assert "[REDACTED_SECRET]" in payload["text"]
        assert "[REDACTED_ID]" in payload["text"]
        _reset_db_caches()

    def test_text_fails_closed_when_unrelated_secret_is_unreadable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ccas.storage.models import BankSecret

        own_pw = "GOOD-PW-55"
        db_path = tmp_path / "ccas.db"
        settings = _configure_env(monkeypatch, tmp_path, db_path)
        asyncio.run(_seed_db(db_path, settings, primaries={"CTBC": own_pw}))

        async def _add_broken() -> None:
            engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
            factory = async_sessionmaker(engine, class_=AsyncSession)
            async with factory() as session:
                session.add(
                    BankSecret(bank_code="BAD", encrypted_password="corrupt-ciphertext")
                )
                await session.commit()
            await engine.dispose()

        asyncio.run(_add_broken())
        pdf_path = _write_pdf(
            tmp_path / "plain.pdf", text=f"secret={own_pw}", password=None
        )
        output_path = tmp_path / "should-not-exist.pdf.enc"

        # With --text: fails closed before opening PDF or writing --output.
        result = CliRunner().invoke(
            cli,
            [
                "decrypt-pdf",
                str(pdf_path),
                "--bank-code",
                "CTBC",
                "--text",
                "--output",
                str(output_path),
            ],
        )

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["code"] == "redaction_unavailable"
        assert "message" in payload
        assert "text" not in payload
        assert own_pw not in result.stdout
        assert not output_path.exists()

        # Without --text: unrelated broken secret is not loaded.
        ok_result = CliRunner().invoke(
            cli,
            [
                "decrypt-pdf",
                str(pdf_path),
                "--bank-code",
                "CTBC",
                "--output",
                str(output_path),
            ],
        )
        assert ok_result.exit_code == 0, ok_result.output
        assert output_path.exists()
        _reset_db_caches()

    def test_decrypt_external_pdf_masks_given_candidates(self, tmp_path: Path) -> None:
        cand = "CAND-MASK-88"
        nid = "B987654321"
        pdf_path = _write_pdf(
            tmp_path / "direct.pdf",
            text=f"pw={cand.lower()} id={nid}",
            password=cand,
        )
        result = decrypt_external_pdf(
            pdf_path,
            [("CTBC", (cand,))],
            extract_text=True,
        )
        assert result.text is not None
        assert cand.lower() not in result.text.lower()
        assert nid not in result.text
        assert "[REDACTED_SECRET]" in result.text
        assert "[REDACTED_ID]" in result.text
