"""Read and encrypt statement PDF bytes using the shared master key."""

from pathlib import Path

from ccas.storage.secrets import MasterKeyManager

_PDF_MAGIC = b"%PDF-"
_FERNET_TOKEN_PREFIX = b"gAAAA"


def is_plaintext_statement_pdf(content: bytes) -> bool:
    """Return whether *content* contains the PDF header in its first 1 KiB."""
    return _PDF_MAGIC in content[:1024]


def is_statement_pdf_ciphertext(content: bytes) -> bool:
    """Return whether *content* has the Fernet token prefix used at rest."""
    return content.startswith(_FERNET_TOKEN_PREFIX)


def decrypt_statement_pdf_bytes(
    content: bytes, master_key_manager: MasterKeyManager
) -> tuple[bytes, bool]:
    """Return PDF bytes and whether *content* was Fernet encrypted.

    Legacy plaintext PDFs are accepted during the upgrade transition. Any
    non-PDF content is treated as ciphertext and must authenticate with the
    configured master key.
    """
    if is_plaintext_statement_pdf(content):
        return content, False
    return master_key_manager.decrypt_bytes(content), True


def read_statement_pdf(path: Path, master_key_manager: MasterKeyManager) -> bytes:
    """Read a legacy plaintext or encrypted statement PDF into memory."""
    content, _encrypted = decrypt_statement_pdf_bytes(
        path.read_bytes(), master_key_manager
    )
    return content
