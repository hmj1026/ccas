"""Safely encrypt legacy statement PDFs in staging with the shared master key.

Exit codes: 0 means conversion completed (password-protected PDFs remain pending
the decrypt stage); 1 means conversion could not be completed safely, such as a
missing or mismatched master key or an I/O failure; 2 means one or more files
were skipped because they were unrecognised or corrupt.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf
from sqlalchemy import select

from ccas.config import Settings, get_settings
from ccas.decryptor.password import resolve_password
from ccas.ingestor.credentials import resolve_bank_credential
from ccas.storage.atomic import atomic_write_bytes_if_unchanged
from ccas.storage.database import get_session_factory
from ccas.storage.models import BankLoginCredential, BankSecret
from ccas.storage.oauth_secrets import read_token_file
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import (
    InvalidStatementPdfError,
    is_plaintext_statement_pdf,
    is_statement_pdf_ciphertext,
    read_statement_pdf,
)

logger = logging.getLogger(__name__)

_SAFE_FAILURE_EXIT = 1
_SKIPPED_FILES_EXIT = 2
_MIN_FERNET_TOKEN_SIZE = 100
_KEY_MISMATCH_GUIDANCE = (
    "master.key does not match existing encrypted data; restore the original "
    "master.key or explicitly give up the old encrypted data before converting."
)


class KeyGuardError(RuntimeError):
    """The existing encryption key could not be safely verified."""


@dataclass(frozen=True)
class _LegacyPdf:
    path: Path
    expected_stat: os.stat_result


@dataclass
class EncryptionSummary:
    """Per-run counts and filenames for every conversion outcome."""

    encrypted_count: int = 0
    skipped_count: int = 0
    pending_decrypt_count: int = 0
    unrecognized_count: int = 0
    failed_count: int = 0
    safe_failure_count: int = 0
    changed_count: int = 0
    stale_temp_count: int = 0
    already_encrypted_files: list[str] = field(default_factory=list)
    pending_decrypt_files: list[str] = field(default_factory=list)
    unrecognized_files: list[str] = field(default_factory=list)
    failed_files: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    stale_temp_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        if self.safe_failure_count:
            return _SAFE_FAILURE_EXIT
        if self.unrecognized_count:
            return _SKIPPED_FILES_EXIT
        return 0


def _add_safe_failure(
    summary: EncryptionSummary, message: str, path: Path | None = None
) -> None:
    summary.failed_count += 1
    summary.safe_failure_count += 1
    if path is not None:
        summary.failed_files.append(str(path))
        message = f"{path}: {message}"
    summary.errors.append(message)
    logger.error("Statement PDF conversion safety failure: %s", message)


def _classify_files(
    root: Path, summary: EncryptionSummary
) -> tuple[list[_LegacyPdf], list[Path]]:
    legacy_pdfs: list[_LegacyPdf] = []
    encrypted_pdfs: list[Path] = []

    try:
        paths = sorted(root.rglob("*"))
    except OSError as exc:
        _add_safe_failure(summary, f"could not enumerate staging files: {exc}", root)
        return legacy_pdfs, encrypted_pdfs

    for path in paths:
        try:
            if not path.is_file():
                continue
            if path.suffix.lower() != ".pdf":
                continue
            snapshot = path.stat()
            with path.open("rb") as staged_pdf:
                header = staged_pdf.read(1024)
        except OSError as exc:
            _add_safe_failure(summary, f"could not inspect staged file: {exc}", path)
            continue

        if is_statement_pdf_ciphertext(header):
            if snapshot.st_size < _MIN_FERNET_TOKEN_SIZE or snapshot.st_size % 4:
                summary.unrecognized_count += 1
                summary.unrecognized_files.append(str(path))
                logger.warning("Unrecognised or truncated staged PDF token: %s", path)
                continue
            summary.skipped_count += 1
            summary.already_encrypted_files.append(str(path))
            encrypted_pdfs.append(path)
            continue

        if not is_plaintext_statement_pdf(header):
            summary.unrecognized_count += 1
            summary.unrecognized_files.append(str(path))
            logger.warning("Unrecognised or corrupt staged PDF: %s", path)
            continue

        try:
            with pikepdf.open(path, password=""):
                pass
        except pikepdf.PasswordError:
            summary.pending_decrypt_count += 1
            summary.pending_decrypt_files.append(str(path))
            logger.info("Statement PDF still requires bank password")
        except pikepdf.PdfError:
            summary.unrecognized_count += 1
            summary.unrecognized_files.append(str(path))
            logger.warning("Corrupt staged PDF skipped: %s", path, exc_info=True)
        except OSError as exc:
            _add_safe_failure(summary, f"could not inspect PDF: {exc}", path)
        else:
            legacy_pdfs.append(_LegacyPdf(path=path, expected_stat=snapshot))

    return legacy_pdfs, encrypted_pdfs


def _validate_staged_key_artifacts(
    encrypted_paths: Sequence[Path], manager: MasterKeyManager
) -> list[Path]:
    invalid_paths: list[Path] = []
    for path in encrypted_paths:
        try:
            read_statement_pdf(path, manager)
        except InvalidStatementPdfError:
            invalid_paths.append(path)
    return invalid_paths


def _validate_existing_key_artifacts(
    settings: Settings,
    manager: MasterKeyManager,
    encrypted_paths: Sequence[Path],
) -> list[Path]:
    """Verify the current key against staged, DB, and OAuth ciphertexts."""
    try:
        invalid_paths = _validate_staged_key_artifacts(encrypted_paths, manager)

        for configured_path in (
            getattr(settings, "gmail_token_path", ""),
            getattr(settings, "gmail_credentials_path", ""),
        ):
            if not configured_path:
                continue
            path = Path(configured_path)
            if path.is_file():
                read_token_file(path, manager)

        async def verify_database_artifacts() -> None:
            async with get_session_factory()() as session:
                bank_codes = await session.scalars(select(BankSecret.bank_code))
                for bank_code in bank_codes.all():
                    await resolve_password(session, settings, bank_code)

                login_rows = await session.execute(
                    select(
                        BankLoginCredential.bank_code,
                        BankLoginCredential.credential_key,
                    )
                )
                for bank_code, credential_key in login_rows.all():
                    await resolve_bank_credential(
                        session, settings, bank_code, credential_key
                    )

        asyncio.run(verify_database_artifacts())
        return invalid_paths
    except Exception as exc:  # noqa: BLE001 -- refuse conversion if key state is uncertain
        raise KeyGuardError(_KEY_MISMATCH_GUIDANCE) from exc


def _validate_master_key_file(manager: MasterKeyManager) -> None:
    if not manager.master_key_path.is_file():
        raise KeyGuardError(
            "master.key is missing; create or restore the established key "
            "before conversion."
        )


def encrypt_staged_pdfs(
    staging_dir: str | Path,
    master_key_manager: MasterKeyManager,
    *,
    key_guard: Callable[[Sequence[Path]], list[Path]] | None = None,
) -> EncryptionSummary:
    """Encrypt unprotected legacy PDFs; leave bank-password PDFs for decrypt stage."""
    root = Path(staging_dir)
    summary = EncryptionSummary()
    try:
        _validate_master_key_file(master_key_manager)
    except KeyGuardError as exc:
        _add_safe_failure(summary, str(exc))
        return summary

    if not root.exists():
        return summary
    if not root.is_dir():
        _add_safe_failure(summary, "staging path is not a directory", root)
        return summary

    try:
        for path in sorted(root.rglob(".*.tmp")):
            if path.is_file():
                summary.stale_temp_count += 1
                summary.stale_temp_files.append(str(path))
                logger.warning(
                    "Stale dot-prefixed temp file left for operator review: %s", path
                )
    except OSError as exc:
        _add_safe_failure(summary, f"could not inspect stale temp files: {exc}", root)

    legacy_pdfs, encrypted_pdfs = _classify_files(root, summary)
    if summary.safe_failure_count:
        return summary
    if not legacy_pdfs:
        return summary

    guard = key_guard or (
        lambda paths: _validate_staged_key_artifacts(paths, master_key_manager)
    )
    try:
        invalid_paths = guard(encrypted_pdfs)
    except Exception as exc:  # noqa: BLE001 -- no conversion before key validation
        _add_safe_failure(summary, str(exc))
        return summary

    for path in invalid_paths:
        summary.skipped_count -= 1
        summary.unrecognized_count += 1
        summary.already_encrypted_files.remove(str(path))
        summary.unrecognized_files.append(str(path))
        logger.warning("Unrecognised encrypted statement file skipped: %s", path)

    for staged_pdf in legacy_pdfs:
        try:
            content = staged_pdf.path.read_bytes()
            if not is_plaintext_statement_pdf(content):
                summary.changed_count += 1
                summary.changed_files.append(str(staged_pdf.path))
                _add_safe_failure(
                    summary,
                    "file changed after inspection; skipped without replacement",
                    staged_pdf.path,
                )
                continue
            ciphertext = master_key_manager.encrypt_bytes(content)
            replaced = atomic_write_bytes_if_unchanged(
                staged_pdf.path,
                ciphertext,
                expected_stat=staged_pdf.expected_stat,
                mode=0o600,
            )
            if not replaced:
                summary.changed_count += 1
                summary.changed_files.append(str(staged_pdf.path))
                _add_safe_failure(
                    summary,
                    "file changed during conversion; skipped without replacement",
                    staged_pdf.path,
                )
            else:
                summary.encrypted_count += 1
                logger.info("Encrypted staged statement PDF: %s", staged_pdf.path)
        except OSError as exc:
            _add_safe_failure(
                summary, f"could not convert file: {exc}", staged_pdf.path
            )

    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Encrypt unprotected legacy statement PDFs in staging.",
        epilog=(
            "Exit codes: 0 conversion completed; 1 conversion could not be completed "
            "safely (key or I/O failure); 2 one or more files were skipped as "
            "unrecognised or corrupt."
        ),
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
    manager = settings.master_key_manager

    def key_guard(encrypted_paths: Sequence[Path]) -> list[Path]:
        return _validate_existing_key_artifacts(settings, manager, encrypted_paths)

    summary = encrypt_staged_pdfs(staging_dir, manager, key_guard=key_guard)
    print(
        "Statement PDF conversion: "
        f"encrypted={summary.encrypted_count} "
        f"skipped_encrypted={summary.skipped_count} "
        f"pending_decrypt={summary.pending_decrypt_count} "
        f"unrecognized={summary.unrecognized_count} "
        f"failed={summary.failed_count} "
        f"changed={summary.changed_count} stale_temp={summary.stale_temp_count}"
    )
    for label, filenames in (
        ("already_encrypted", summary.already_encrypted_files),
        ("pending_decrypt", summary.pending_decrypt_files),
        ("unrecognized", summary.unrecognized_files),
        ("failed", summary.failed_files),
        ("changed", summary.changed_files),
        ("stale_temp", summary.stale_temp_files),
    ):
        for filename in filenames:
            print(f"{label}: {filename}")
    for error in summary.errors:
        print(f"conversion_error: {error}")
    return summary.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
