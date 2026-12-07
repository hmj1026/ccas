"""Encrypt legacy statement PDFs in staging with the shared master key."""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ccas.config import get_settings
from ccas.storage.atomic import atomic_write_bytes
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import (
    decrypt_statement_pdf_bytes,
    is_plaintext_statement_pdf,
)

logger = logging.getLogger(__name__)


@dataclass
class EncryptionSummary:
    """Per-run counts for the staged statement PDF conversion."""

    encrypted_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    errors: list[str] = field(default_factory=list)


def encrypt_staged_pdfs(
    staging_dir: str | Path, master_key_manager: MasterKeyManager
) -> EncryptionSummary:
    """Encrypt plaintext PDFs in place and validate files already encrypted."""
    root = Path(staging_dir)
    summary = EncryptionSummary()
    if not root.exists():
        return summary
    if not root.is_dir():
        summary.failed_count += 1
        summary.errors.append(f"staging path is not a directory: {root}")
        logger.error(summary.errors[-1])
        return summary

    for pdf_path in sorted(root.rglob("*")):
        if pdf_path.suffix.lower() != ".pdf" or not pdf_path.is_file():
            continue
        try:
            content = pdf_path.read_bytes()
            if is_plaintext_statement_pdf(content):
                atomic_write_bytes(
                    pdf_path,
                    master_key_manager.encrypt_bytes(content),
                    mode=0o600,
                )
                summary.encrypted_count += 1
                logger.info("Encrypted staged statement PDF: %s", pdf_path)
                continue

            plaintext, encrypted = decrypt_statement_pdf_bytes(
                content, master_key_manager
            )
            if not encrypted or not is_plaintext_statement_pdf(plaintext):
                raise ValueError("file is neither a plaintext PDF nor PDF ciphertext")
            summary.skipped_count += 1
        except Exception as exc:  # noqa: BLE001 -- report all files, then fail CLI
            error = f"{pdf_path}: {exc}"
            summary.failed_count += 1
            summary.errors.append(error)
            logger.error("Statement PDF conversion failed: %s", error, exc_info=True)

    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Encrypt legacy plaintext statement PDFs in staging."
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        help="staging directory (defaults to the configured CCAS staging_dir)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    staging_dir = args.staging_dir or Path(settings.staging_dir)
    summary = encrypt_staged_pdfs(staging_dir, settings.master_key_manager)
    print(
        "Statement PDF conversion: "
        f"encrypted={summary.encrypted_count} "
        f"skipped={summary.skipped_count} failed={summary.failed_count}"
    )
    return 1 if summary.failed_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
