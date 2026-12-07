"""Read and encrypt statement PDF bytes using the shared master key."""

import base64
import binascii
from pathlib import Path

from ccas.storage.secrets import MasterKeyManager

_PDF_MAGIC = b"%PDF-"
_FERNET_TOKEN_PREFIX = b"gAAAA"


class InvalidStatementPdfError(ValueError):
    """Stored content is neither a PDF nor a well-formed Fernet token."""


def is_plaintext_statement_pdf(content: bytes) -> bool:
    """Return whether *content* contains the PDF header in its first 1 KiB."""
    return _PDF_MAGIC in content[:1024]


def is_statement_pdf_ciphertext(content: bytes) -> bool:
    """Return whether *content* begins with the Fernet prefix used at rest."""
    return content.startswith(_FERNET_TOKEN_PREFIX)


def has_fernet_token_shape(content: bytes) -> bool:
    """Return whether *content* has a complete, structurally valid Fernet token."""
    if not content.startswith(_FERNET_TOKEN_PREFIX) or len(content) < 100:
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
