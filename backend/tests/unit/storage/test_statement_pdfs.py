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
