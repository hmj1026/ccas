"""Staged statement PDF conversion tests."""

import os
from io import BytesIO
from pathlib import Path

import pikepdf
import pytest

from ccas.storage.oauth_secrets import write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError
from ccas.tools.encrypt_statement_pdfs import encrypt_staged_pdfs


class _EmptyResult:
    def all(self):
        return []


class _EmptySession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def scalars(self, _statement):
        return _EmptyResult()

    async def execute(self, _statement):
        return _EmptyResult()


def _pdf_bytes(*, password: str | None = None) -> bytes:
    output = BytesIO()
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        if password:
            pdf.save(
                output,
                encryption=pikepdf.Encryption(owner="owner", user=password),
            )
        else:
            pdf.save(output)
    return output.getvalue()


def test_encrypt_staged_pdfs_is_idempotent_and_skips_ciphertext(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    bank_dir = staging / "CTBC"
    bank_dir.mkdir(parents=True)
    legacy_path = bank_dir / "legacy.pdf"
    encrypted_path = bank_dir / "encrypted.pdf"
    legacy_pdf = _pdf_bytes()
    encrypted_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    manager = MasterKeyManager(tmp_path / "master.key")
    encrypted_bytes = manager.encrypt_bytes(encrypted_pdf)
    encrypted_path.write_bytes(encrypted_bytes)

    first = encrypt_staged_pdfs(staging, manager)
    first_legacy_ciphertext = legacy_path.read_bytes()
    second = encrypt_staged_pdfs(staging, manager)

    assert (first.encrypted_count, first.skipped_count, first.failed_count) == (
        1,
        1,
        0,
    )
    assert (second.encrypted_count, second.skipped_count, second.failed_count) == (
        0,
        2,
        0,
    )
    assert manager.decrypt_bytes(first_legacy_ciphertext) == legacy_pdf
    assert encrypted_path.read_bytes() == encrypted_bytes
    assert legacy_path.read_bytes() == first_legacy_ciphertext


def test_existing_ciphertext_is_skipped_without_decryption(
    tmp_path: Path, monkeypatch
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    manager = MasterKeyManager(tmp_path / "master.key")
    path = staging / "already-encrypted.pdf"
    path.write_bytes(manager.encrypt_bytes(b"%PDF-1.7\nsynthetic statement\n"))

    def unexpected_decrypt(_content: bytes) -> bytes:
        pytest.fail("converter must not decrypt existing ciphertext")

    monkeypatch.setattr(manager, "decrypt_bytes", unexpected_decrypt)

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.skipped_count == 1
    assert summary.failed_count == 0


def test_password_protected_legacy_pdf_waits_for_decrypt_stage(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    path = staging / "pending.pdf"
    protected_pdf = BytesIO()
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(
            protected_pdf,
            encryption=pikepdf.Encryption(owner="owner", user="bank-password"),
        )
    original = protected_pdf.getvalue()
    path.write_bytes(original)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.encrypted_count == 0
    assert summary.pending_decrypt_count == 1
    assert summary.failed_count == 0
    assert path.read_bytes() == original


def test_conversion_counts_write_failure_and_preserves_source(
    tmp_path: Path, monkeypatch
) -> None:
    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    pdf_path = staging / "legacy.pdf"
    plaintext = _pdf_bytes()
    pdf_path.write_bytes(plaintext)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()

    def fail_write(path, data, *, expected_stat, mode=None):
        raise OSError("disk full")

    monkeypatch.setattr(
        "ccas.storage.statement_pdfs.atomic_write_bytes_if_unchanged", fail_write
    )

    summary = tool.encrypt_staged_pdfs(staging, manager)

    assert (summary.encrypted_count, summary.skipped_count, summary.failed_count) == (
        0,
        0,
        1,
    )
    assert pdf_path.read_bytes() == plaintext
    assert not list(staging.glob(".*.tmp"))


def test_cli_returns_nonzero_when_a_pdf_cannot_be_converted(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "broken.pdf").write_bytes(b"not a PDF or Fernet token")
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    monkeypatch.setattr(
        tool,
        "get_settings",
        lambda: SimpleNamespace(staging_dir=str(staging), master_key_manager=manager),
    )

    assert tool.main([]) == 5
    output = capsys.readouterr().out
    assert "unrecognized=1" in output
    assert str(staging / "broken.pdf") in output


def test_cli_returns_safety_code_when_legacy_conversion_write_fails(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "legacy.pdf").write_bytes(_pdf_bytes())
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    monkeypatch.setattr(
        tool,
        "get_settings",
        lambda: SimpleNamespace(staging_dir=str(staging), master_key_manager=manager),
    )
    monkeypatch.setattr(
        "ccas.storage.statement_pdfs.atomic_write_bytes_if_unchanged",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: _EmptySession, raising=False
    )

    assert tool.main([]) == 3
    output = capsys.readouterr().out
    assert "failed=1" in output
    assert "legacy.pdf" in output


def test_cli_converts_fresh_install_legacy_pdf_with_existing_key(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    path = staging / "legacy.pdf"
    plaintext = _pdf_bytes()
    path.write_bytes(plaintext)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )
    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: _EmptySession, raising=False
    )

    assert tool.main([]) == 0
    assert manager.decrypt_bytes(path.read_bytes()) == plaintext
    assert "encrypted=1" in capsys.readouterr().out


def test_converter_help_documents_distinct_exit_codes() -> None:
    from ccas.tools.encrypt_statement_pdfs import build_parser

    help_text = build_parser().format_help()

    assert "Exit codes" in help_text
    assert "3" in help_text
    assert "4" in help_text
    assert "5" in help_text
    assert "--accept-current-key" in help_text


def test_key_guard_refuses_legacy_conversion_when_staged_ciphertext_mismatches(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    old_key = MasterKeyManager(tmp_path / "old.key")
    new_key = MasterKeyManager(tmp_path / "new.key")
    protected_artifact = staging / "encrypted.pdf"
    protected_artifact.write_bytes(
        old_key.encrypt_bytes(b"%PDF-1.7\nexisting statement\n")
    )
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    new_key.get_fernet()

    summary = encrypt_staged_pdfs(staging, new_key)

    assert summary.key_guard_refusal_count == 1
    assert summary.exit_code == 4
    assert summary.encrypted_count == 0
    assert legacy_path.read_bytes() == legacy_pdf


def test_cli_key_guard_refusal_returns_distinct_code_and_leaves_plaintext(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    old_key = MasterKeyManager(tmp_path / "old.key")
    manager = MasterKeyManager(tmp_path / "new.key")
    manager.get_fernet()
    (staging / "encrypted.pdf").write_bytes(
        old_key.encrypt_bytes(b"%PDF-1.7\nexisting statement\n")
    )
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )
    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: _EmptySession, raising=False
    )

    code = tool.main([])

    output = capsys.readouterr().out
    assert code == 4
    assert legacy_path.read_bytes() == legacy_pdf
    assert "master.key does not match existing encrypted data" in output
    assert "--accept-current-key" in output


def test_cli_accept_current_key_converts_despite_mismatching_artifact(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    old_key = MasterKeyManager(tmp_path / "old.key")
    manager = MasterKeyManager(tmp_path / "new.key")
    manager.get_fernet()
    (staging / "encrypted.pdf").write_bytes(
        old_key.encrypt_bytes(b"%PDF-1.7\nexisting statement\n")
    )
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )
    monkeypatch.setattr(tool, "get_settings", lambda: settings)

    code = tool.main(["--accept-current-key"])

    assert code == 0
    assert manager.decrypt_bytes(legacy_path.read_bytes()) == legacy_pdf
    assert "accepting the current master.key" in capsys.readouterr().err


def test_cli_reports_non_key_token_error_as_verification_failure(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_path.write_bytes(_pdf_bytes())
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    token_path = tmp_path / "token.json"
    token_path.write_bytes(b"\xff\xfe")
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(token_path),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )
    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: _EmptySession, raising=False
    )

    code = tool.main([])

    output = capsys.readouterr().out
    assert code == 4
    assert legacy_path.read_bytes().startswith(b"%PDF-")
    assert "Gmail token" in output
    assert "UnicodeDecodeError" in output
    assert "master.key does not match existing encrypted data" not in output


def test_cli_treats_missing_database_tables_as_no_key_artifacts(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )

    class MissingTablesSession(_EmptySession):
        async def scalars(self, _statement):
            raise OperationalError(
                "SELECT bank_secrets.bank_code",
                {},
                sqlite3.OperationalError("no such table: bank_secrets"),
            )

        async def execute(self, _statement):
            raise OperationalError(
                "SELECT bank_login_credentials.bank_code",
                {},
                sqlite3.OperationalError("no such table: bank_login_credentials"),
            )

    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: MissingTablesSession, raising=False
    )

    assert tool.main([]) == 0
    assert manager.decrypt_bytes(legacy_path.read_bytes()) == legacy_pdf


def test_cli_treats_missing_database_as_no_key_artifacts(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )

    def no_database():
        raise OperationalError(
            "connect",
            {},
            sqlite3.OperationalError("unable to open database file"),
        )

    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(tool, "get_session_factory", no_database, raising=False)

    assert tool.main([]) == 0
    assert manager.decrypt_bytes(legacy_path.read_bytes()) == legacy_pdf


def test_cli_reports_empty_master_key_without_value_error_traceback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    key_path = tmp_path / "master.key"
    key_path.write_bytes(b"")
    manager = MasterKeyManager(key_path)
    settings = SimpleNamespace(staging_dir=str(staging), master_key_manager=manager)
    monkeypatch.setattr(tool, "get_settings", lambda: settings)

    code = tool.main([])

    output = capsys.readouterr().out
    assert code == 4
    assert legacy_path.read_bytes() == legacy_pdf
    assert "master.key is empty or invalid" in output
    assert "Traceback" not in output


def test_converter_requires_existing_master_key_and_does_not_create_one(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    manager = MasterKeyManager(tmp_path / "missing" / "master.key")

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.key_guard_refusal_count == 1
    assert summary.exit_code == 4
    assert legacy_path.read_bytes() == legacy_pdf
    assert not manager.master_key_path.exists()


def test_cli_key_guard_checks_encrypted_gmail_token_before_conversion(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    old_key = MasterKeyManager(tmp_path / "old.key")
    new_key = MasterKeyManager(tmp_path / "new.key")
    new_key.get_fernet()
    token_path = tmp_path / "token.json"
    write_encrypted_token_file(token_path, '{"access_token":"secret"}', old_key)
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=new_key,
        gmail_token_path=str(token_path),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )

    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: _EmptySession, raising=False
    )

    code = tool.main([])

    assert code == 4
    assert legacy_path.read_bytes() == legacy_pdf
    output = capsys.readouterr().out
    assert "restore the original master.key" in output
    assert str(token_path) not in output


def test_cli_key_guard_checks_bank_secret_and_login_credential_rows(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from types import SimpleNamespace

    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    legacy_path = staging / "legacy.pdf"
    legacy_pdf = _pdf_bytes()
    legacy_path.write_bytes(legacy_pdf)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    settings = SimpleNamespace(
        staging_dir=str(staging),
        master_key_manager=manager,
        gmail_token_path=str(tmp_path / "missing-token.json"),
        gmail_credentials_path=str(tmp_path / "missing-credentials.json"),
    )

    class Rows:
        def __init__(self, values):
            self.values = values

        def all(self):
            return self.values

    class ArtifactSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def scalars(self, _statement):
            return Rows(["CTBC"])

        async def execute(self, _statement):
            return Rows([("FUBON", "NATIONAL_ID")])

    async def decrypt_pdf_password(_session, _settings, _bank_code):
        return "valid-password"

    async def decrypt_login_credential(_session, _settings, _bank_code, _key):
        raise MasterKeyMismatchError("private mismatch detail")

    monkeypatch.setattr(tool, "get_settings", lambda: settings)
    monkeypatch.setattr(
        tool, "get_session_factory", lambda: ArtifactSession, raising=False
    )
    monkeypatch.setattr(tool, "resolve_password", decrypt_pdf_password, raising=False)
    monkeypatch.setattr(
        tool, "resolve_bank_credential", decrypt_login_credential, raising=False
    )

    assert tool.main([]) == 4
    assert legacy_path.read_bytes() == legacy_pdf
    output = capsys.readouterr().out
    assert "restore the original master.key" in output
    assert "private mismatch detail" not in output


def test_converter_does_not_replace_file_changed_during_conversion(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    path = staging / "legacy.pdf"
    original = _pdf_bytes()
    changed = _pdf_bytes()
    path.write_bytes(original)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()
    original_encrypt = manager.encrypt_bytes

    def mutate_before_replace(content: bytes) -> bytes:
        path.write_bytes(changed)
        current = path.stat()
        os.utime(path, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000))
        return original_encrypt(content)

    manager.encrypt_bytes = mutate_before_replace  # type: ignore[method-assign]

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.changed_count == 1
    assert summary.safe_failure_count == 1
    assert summary.encrypted_count == 0
    assert path.read_bytes() == changed


def test_converter_reports_but_does_not_remove_stale_temp_files(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    stale = staging / ".statement.pdf.crash.tmp"
    stale.write_bytes(b"possible old plaintext temp")
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.stale_temp_count == 1
    assert str(stale) in summary.stale_temp_files
    assert stale.read_bytes() == b"possible old plaintext temp"


def test_converter_picks_up_manual_fubon_staging_on_next_run(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    fubon_staging = staging / "FUBON"
    fubon_staging.mkdir(parents=True)
    manual_pdf = fubon_staging / "manual-2026-03.pdf"
    plaintext = _pdf_bytes()
    manual_pdf.write_bytes(plaintext)
    manager = MasterKeyManager(tmp_path / "master.key")
    manager.get_fernet()

    summary = encrypt_staged_pdfs(staging, manager)

    assert summary.encrypted_count == 1
    assert manager.decrypt_bytes(manual_pdf.read_bytes()) == plaintext
