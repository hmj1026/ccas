"""Stored statement PDF format and key error classification tests."""

from pathlib import Path

import pytest

from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError
from ccas.storage.statement_pdfs import (
    InvalidStatementPdfError,
    decrypt_statement_pdf_bytes,
)


@pytest.mark.parametrize("content", [b"", b"<html>not a statement</html>"])
def test_non_pdf_non_token_content_is_classified_as_corrupt(
    content: bytes, tmp_path: Path
) -> None:
    manager = MasterKeyManager(tmp_path / "master.key")

    with pytest.raises(InvalidStatementPdfError, match="not a valid statement PDF"):
        decrypt_statement_pdf_bytes(content, manager)


def test_truncated_fernet_prefix_is_classified_as_corrupt(tmp_path: Path) -> None:
    manager = MasterKeyManager(tmp_path / "master.key")
    token = manager.encrypt_bytes(b"%PDF-1.7\nsynthetic statement\n")

    with pytest.raises(InvalidStatementPdfError, match="not a valid statement PDF"):
        decrypt_statement_pdf_bytes(token[:20], manager)


def test_valid_fernet_shape_with_wrong_key_is_classified_as_key_mismatch(
    tmp_path: Path,
) -> None:
    original = MasterKeyManager(tmp_path / "original.key")
    wrong = MasterKeyManager(tmp_path / "wrong.key")
    token = original.encrypt_bytes(b"%PDF-1.7\nsynthetic statement\n")

    with pytest.raises(MasterKeyMismatchError):
        decrypt_statement_pdf_bytes(token, wrong)


_PDF = b"%PDF-1.7\nsynthetic statement\n"


def test_write_statement_pdf_stores_fernet_ciphertext_with_owner_only_mode(
    tmp_path: Path,
) -> None:
    from ccas.storage.statement_pdfs import read_statement_pdf, write_statement_pdf

    manager = MasterKeyManager(tmp_path / "master.key")
    target = tmp_path / "CTBC" / "bill.pdf"

    assert write_statement_pdf(target, _PDF, manager) is True

    stored = target.read_bytes()
    assert _PDF not in stored and b"%PDF" not in stored
    assert (target.stat().st_mode & 0o777) == 0o600
    assert read_statement_pdf(target, manager) == _PDF


def test_write_statement_pdf_refuses_to_re_encrypt_ciphertext(tmp_path: Path) -> None:
    from ccas.storage.statement_pdfs import write_statement_pdf

    manager = MasterKeyManager(tmp_path / "master.key")
    token = manager.encrypt_bytes(_PDF)
    target = tmp_path / "bill.pdf"

    with pytest.raises(InvalidStatementPdfError):
        write_statement_pdf(target, token, manager)
    assert not target.exists()


def test_write_statement_pdf_skips_when_file_changed(tmp_path: Path) -> None:
    import os

    from ccas.storage.statement_pdfs import write_statement_pdf

    manager = MasterKeyManager(tmp_path / "master.key")
    target = tmp_path / "bill.pdf"
    target.write_bytes(_PDF)
    snapshot = target.stat()
    target.write_bytes(_PDF + b"changed")
    os.utime(target, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns + 10**9))

    assert write_statement_pdf(target, _PDF, manager, expected_stat=snapshot) is False
    assert target.read_bytes() == _PDF + b"changed"


def test_classify_statement_pdf_header(tmp_path: Path) -> None:
    from ccas.storage.statement_pdfs import (
        StoredStatementPdfKind,
        classify_statement_pdf_header,
    )

    manager = MasterKeyManager(tmp_path / "master.key")
    token = manager.encrypt_bytes(_PDF)

    def kind(header: bytes, size: int) -> StoredStatementPdfKind:
        return classify_statement_pdf_header(header, file_size=size)

    assert kind(_PDF, len(_PDF)) is StoredStatementPdfKind.PLAINTEXT
    assert kind(token[:1024], len(token)) is StoredStatementPdfKind.CIPHERTEXT
    assert kind(token[:20], 20) is StoredStatementPdfKind.TRUNCATED_CIPHERTEXT
    assert (
        kind(token[:1024], len(token) - 1)
        is StoredStatementPdfKind.TRUNCATED_CIPHERTEXT
    )
    assert kind(b"<html>", 6) is StoredStatementPdfKind.UNRECOGNIZED


def test_is_statement_pdf_ciphertext_file_peeks_prefix(tmp_path: Path) -> None:
    from ccas.storage.statement_pdfs import is_statement_pdf_ciphertext_file

    manager = MasterKeyManager(tmp_path / "master.key")
    plain = tmp_path / "plain.pdf"
    cipher = tmp_path / "cipher.pdf"
    plain.write_bytes(_PDF)
    cipher.write_bytes(manager.encrypt_bytes(_PDF))

    assert is_statement_pdf_ciphertext_file(plain) is False
    assert is_statement_pdf_ciphertext_file(cipher) is True
