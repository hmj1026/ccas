"""Staged statement PDF conversion tests."""

from pathlib import Path

from ccas.storage.secrets import MasterKeyManager
from ccas.tools.encrypt_statement_pdfs import encrypt_staged_pdfs


def test_encrypt_staged_pdfs_is_idempotent_and_skips_ciphertext(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    bank_dir = staging / "CTBC"
    bank_dir.mkdir(parents=True)
    legacy_path = bank_dir / "legacy.pdf"
    encrypted_path = bank_dir / "encrypted.pdf"
    legacy_pdf = b"%PDF-1.7\nsynthetic statement layout\n"
    encrypted_pdf = b"%PDF-1.7\npreviously converted\n"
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


def test_conversion_counts_write_failure_and_preserves_source(
    tmp_path: Path, monkeypatch
) -> None:
    import ccas.tools.encrypt_statement_pdfs as tool

    staging = tmp_path / "staging"
    staging.mkdir()
    pdf_path = staging / "legacy.pdf"
    plaintext = b"%PDF-1.7\nsynthetic statement layout\n"
    pdf_path.write_bytes(plaintext)
    manager = MasterKeyManager(tmp_path / "master.key")

    def fail_write(path, data, *, mode=None):
        raise OSError("disk full")

    monkeypatch.setattr(tool, "atomic_write_bytes", fail_write)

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
    monkeypatch.setattr(
        tool,
        "get_settings",
        lambda: SimpleNamespace(staging_dir=str(staging), master_key_manager=manager),
    )

    assert tool.main([]) == 1
    assert "failed=1" in capsys.readouterr().out
