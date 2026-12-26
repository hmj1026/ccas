"""ADR-0003 owner of statement PDFs at rest: classify, read, and write.

Every statement PDF written to staging goes through ``write_statement_pdf``,
which Fernet-encrypts with the shared master key and atomically replaces the
file with owner-only (``0o600``) permissions; plaintext never reaches disk.
Readers accept both ciphertext and legacy plaintext during the upgrade
transition.
"""

import base64
import binascii
import os
from enum import Enum
from pathlib import Path

from ccas.storage.atomic import atomic_write_bytes, atomic_write_bytes_if_unchanged
from ccas.storage.secrets import MasterKeyManager

_PDF_MAGIC = b"%PDF-"
_FERNET_TOKEN_PREFIX = b"gAAAA"
_MIN_FERNET_TOKEN_SIZE = 100
_STATEMENT_PDF_FILE_MODE = 0o600
STATEMENT_PDF_HEADER_SIZE = 1024
"""Bytes of a stored file that ``classify_statement_pdf_header`` needs."""


class StoredStatementPdfKind(Enum):
    """What a stored statement file looks like from its header and size."""

    PLAINTEXT = "plaintext"
    CIPHERTEXT = "ciphertext"
    TRUNCATED_CIPHERTEXT = "truncated_ciphertext"
    UNRECOGNIZED = "unrecognized"


class InvalidStatementPdfError(ValueError):
    """Stored content is neither a PDF nor a well-formed Fernet token."""


def is_plaintext_statement_pdf(content: bytes) -> bool:
    """Return whether *content* contains the PDF header in its first 1 KiB."""
    return _PDF_MAGIC in content[:STATEMENT_PDF_HEADER_SIZE]


def is_statement_pdf_ciphertext(content: bytes) -> bool:
    """Return whether *content* begins with the Fernet prefix used at rest."""
    return content.startswith(_FERNET_TOKEN_PREFIX)


def is_statement_pdf_ciphertext_file(path: Path) -> bool:
    """Peek at *path*'s prefix and return whether it is stored as ciphertext."""
    with path.open("rb") as stored:
        return is_statement_pdf_ciphertext(stored.read(len(_FERNET_TOKEN_PREFIX)))


def classify_statement_pdf_header(
    header: bytes, *, file_size: int
) -> StoredStatementPdfKind:
    """Classify a stored file from its first ``STATEMENT_PDF_HEADER_SIZE`` bytes.

    A Fernet-prefixed file whose size cannot hold a complete base64 token is
    reported as truncated rather than ciphertext.
    """
    if is_statement_pdf_ciphertext(header):
        if file_size < _MIN_FERNET_TOKEN_SIZE or file_size % 4:
            return StoredStatementPdfKind.TRUNCATED_CIPHERTEXT
        return StoredStatementPdfKind.CIPHERTEXT
    if is_plaintext_statement_pdf(header):
        return StoredStatementPdfKind.PLAINTEXT
    return StoredStatementPdfKind.UNRECOGNIZED


def has_fernet_token_shape(content: bytes) -> bool:
    """Return whether *content* has a complete, structurally valid Fernet token."""
    if (
        not content.startswith(_FERNET_TOKEN_PREFIX)
        or len(content) < _MIN_FERNET_TOKEN_SIZE
    ):
        return False
    if len(content) % 4:
        return False
    try:
        token = base64.b64decode(content, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return False
    # Fernet: version + timestamp + IV + one or more AES blocks + HMAC-SHA256.
    return len(token) >= 73 and token[0] == 0x80 and (len(token) - 57) % 16 == 0


def decrypt_statement_pdf_bytes(
    content: bytes, master_key_manager: MasterKeyManager
) -> tuple[bytes, bool]:
    """Return PDF bytes and whether *content* was Fernet encrypted.

    Legacy plaintext PDFs are accepted during the upgrade transition. Only
    well-formed Fernet tokens are sent to the key manager, so corrupt content
    cannot be misreported as a master key mismatch.
    """
    if is_plaintext_statement_pdf(content):
        return content, False
    if not has_fernet_token_shape(content):
        raise InvalidStatementPdfError(
            "file is not a valid statement PDF or Fernet token"
        )
    plaintext = master_key_manager.decrypt_bytes(content)
    if not is_plaintext_statement_pdf(plaintext):
        raise InvalidStatementPdfError("decrypted statement content is not a PDF")
    return plaintext, True


def read_statement_pdf(path: Path, master_key_manager: MasterKeyManager) -> bytes:
    """Read a legacy plaintext or encrypted statement PDF into memory."""
    content, _encrypted = read_statement_pdf_bytes(path, master_key_manager)
    return content


def read_statement_pdf_bytes(
    path: Path, master_key_manager: MasterKeyManager
) -> tuple[bytes, bool]:
    """Read and decode a staged PDF once, returning bytes and encryption state."""
    return decrypt_statement_pdf_bytes(path.read_bytes(), master_key_manager)


def write_statement_pdf(
    path: Path,
    plaintext: bytes,
    master_key_manager: MasterKeyManager,
    *,
    expected_stat: os.stat_result | None = None,
) -> bool:
    """Encrypt *plaintext* PDF bytes and atomically store them at *path*.

    The file is written with mode ``0o600`` via temp-then-rename, so neither
    plaintext nor a partial file is ever left at *path*. With ``expected_stat``
    the replacement happens only if *path* still matches that snapshot.

    Returns:
        False only when ``expected_stat`` was given and *path* changed or
        disappeared; True once the ciphertext is in place.

    Raises:
        InvalidStatementPdfError: *plaintext* is already Fernet ciphertext,
            which would otherwise be double-encrypted and become unreadable.
    """
    if is_statement_pdf_ciphertext(plaintext):
        raise InvalidStatementPdfError("refusing to re-encrypt statement ciphertext")
    ciphertext = master_key_manager.encrypt_bytes(plaintext)
    if expected_stat is None:
        atomic_write_bytes(path, ciphertext, mode=_STATEMENT_PDF_FILE_MODE)
        return True
    return atomic_write_bytes_if_unchanged(
        path,
        ciphertext,
        expected_stat=expected_stat,
        mode=_STATEMENT_PDF_FILE_MODE,
    )
