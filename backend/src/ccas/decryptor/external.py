"""In-memory PDF unlock helper for external statements (Issue #312).

For the ``decrypt-pdf`` path, follows ADR-0001 (never stores, logs, or returns
any password) and ADR-0003 (never writes plaintext PDF bytes to disk; optional
``--output`` is always Fernet-encrypted via ``write_statement_pdf``).
``extract_pdf_text`` returns unmasked text, which can contain a password, and
is for ADR-0007 encrypted storage only.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pikepdf
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser.base import InMemoryPdf
from ccas.parser.pages import open_statement_pages
from ccas.services.identity import contains_sensitive_data
from ccas.services.redaction import load_redaction_secrets, redact_text
from ccas.storage import bank_credentials
from ccas.storage.models import BankConfig
from ccas.storage.paths import normalize_bank_code
from ccas.storage.secrets import MasterKeyManager
from ccas.storage.statement_pdfs import write_statement_pdf

if TYPE_CHECKING:
    from ccas.config import Settings

logger = logging.getLogger(__name__)

_SQLITE_ASYNC_PREFIX = "sqlite+aiosqlite:///"


class OutputPathError(ValueError):
    """Raised when ``--output`` targets a protected runtime path."""


@dataclass(frozen=True)
class ExternalDecryptResult:
    """Structured outcome of attempting to unlock an external PDF.

    Never contains any plaintext password or ciphertext secret (ADR-0001).
    """

    unlocked: bool
    already_unencrypted: bool
    matched_bank_code: str | None = None
    candidate_index: int | None = None
    page_count: int | None = None
    tried_banks: tuple[str, ...] = ()
    tried_count: int = 0
    password_rule_hint: str | None = None
    text: str | None = None
    output_path: str | None = None
    output_encrypted: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the compact CLI JSON contract."""
        payload: dict[str, Any] = {
            "unlocked": self.unlocked,
            "already_unencrypted": self.already_unencrypted,
            "matched_bank_code": self.matched_bank_code,
            "candidate_index": self.candidate_index,
            "page_count": self.page_count,
            "tried_banks": list(self.tried_banks),
            "tried_count": self.tried_count,
        }
        if not self.unlocked and self.password_rule_hint is not None:
            payload["password_rule_hint"] = self.password_rule_hint
        if self.text is not None:
            payload["text"] = self.text
        if self.output_path is not None:
            payload["output_path"] = self.output_path
            payload["output_encrypted"] = self.output_encrypted
        return payload


@dataclass(frozen=True)
class UnlockedPdf:
    """Decrypted PDF held only in memory."""

    pdf_bytes: bytes = field(repr=False)
    page_count: int


def _serialize_unlocked_pdf(pdf: pikepdf.Pdf) -> UnlockedPdf:
    buffer = BytesIO()
    pdf.save(buffer)
    return UnlockedPdf(pdf_bytes=buffer.getvalue(), page_count=len(pdf.pages))


def unlock_pdf_bytes(data: bytes, candidates: Sequence[str]) -> UnlockedPdf | None:
    """Try opening without a password, then in candidate order. Invalid PDFs raise."""
    for password in chain(("",), candidates):
        try:
            pdf = pikepdf.open(BytesIO(data), password=password)
        except pikepdf.PasswordError:
            continue
        with pdf:
            return _serialize_unlocked_pdf(pdf)
    return None


def extract_pdf_text(data: bytes, source_name: str) -> str:
    """Extract raw page text for encrypted storage under ADR-0007.

    Callers must never log or return this text unmasked.
    """
    with open_statement_pages(InMemoryPdf(data, source_name)) as pages:
        return "\n".join(page.text() for page in pages)


def _derive_sqlite_path(database_url: str) -> Path | None:
    if not database_url.startswith(_SQLITE_ASYNC_PREFIX):
        return None
    raw_path = database_url.removeprefix(_SQLITE_ASYNC_PREFIX).split("?", 1)[0]
    if not raw_path or raw_path == ":memory:":
        return None
    return Path(raw_path).resolve()


def _validate_output_path(
    output_path: Path | None,
    *,
    overwrite: bool,
    settings: Settings | None = None,
) -> None:
    if output_path is None:
        return
    resolved = output_path.resolve()
    if settings is not None:
        master_key_dir = settings.master_key_path.resolve().parent
        if resolved == master_key_dir or resolved.is_relative_to(master_key_dir):
            raise OutputPathError("Refusing to write inside the master.key directory.")
        protected_files: list[Path] = [
            Path(settings.gmail_token_path).resolve(),
            Path(settings.gmail_credentials_path).resolve(),
        ]
        db_path = _derive_sqlite_path(settings.database_url)
        if db_path is not None:
            protected_files.append(db_path)
        if resolved in protected_files:
            raise OutputPathError("Refusing to overwrite a protected runtime file.")
    if output_path.exists() and not overwrite:
        raise FileExistsError(
            "Output file already exists; pass --overwrite to replace it."
        )


def _finalize_unlocked_pdf(
    pdf: pikepdf.Pdf,
    *,
    source_name: str,
    already_unencrypted: bool,
    matched_bank_code: str | None,
    candidate_index: int | None,
    tried_banks: tuple[str, ...],
    tried_count: int,
    text_secrets: Sequence[str] | None,
    output_path: Path | None,
    master_key_manager: MasterKeyManager | None,
) -> ExternalDecryptResult:
    unlocked = _serialize_unlocked_pdf(pdf)
    text = (
        redact_text(extract_pdf_text(unlocked.pdf_bytes, source_name), text_secrets)
        if text_secrets is not None
        else None
    )
    output_path_str: str | None = None
    output_encrypted = False
    if output_path is not None:
        if master_key_manager is None:
            raise ValueError("master_key_manager is required when output_path is set")
        write_statement_pdf(output_path, unlocked.pdf_bytes, master_key_manager)
        output_path_str = str(output_path)
        output_encrypted = True

    return ExternalDecryptResult(
        unlocked=True,
        already_unencrypted=already_unencrypted,
        matched_bank_code=matched_bank_code,
        candidate_index=candidate_index,
        page_count=unlocked.page_count,
        tried_banks=tried_banks,
        tried_count=tried_count,
        text=text,
        output_path=output_path_str,
        output_encrypted=output_encrypted,
    )


def _ensure_pdf_exists(file_path: Path) -> None:
    if not file_path.is_file():
        raise FileNotFoundError(f"PDF file not found: {file_path}")


def _try_open_unencrypted(
    file_path: Path,
    *,
    text_secrets: Sequence[str] | None,
    output_path: Path | None,
    master_key_manager: MasterKeyManager | None,
) -> ExternalDecryptResult | None:
    try:
        with pikepdf.open(file_path) as pdf:
            return _finalize_unlocked_pdf(
                pdf,
                source_name=file_path.name,
                already_unencrypted=True,
                matched_bank_code=None,
                candidate_index=None,
                tried_banks=(),
                tried_count=0,
                text_secrets=text_secrets,
                output_path=output_path,
                master_key_manager=master_key_manager,
            )
    except pikepdf.PasswordError:
        return None


def _try_candidate_passwords(
    file_path: Path,
    bank_candidates: Sequence[tuple[str, Sequence[str]]],
    *,
    text_secrets: Sequence[str] | None,
    output_path: Path | None,
    master_key_manager: MasterKeyManager | None,
    password_rule_hint: str | None,
) -> ExternalDecryptResult:
    tried_banks: list[str] = []
    tried_count = 0
    for bank_code, candidates in bank_candidates:
        if not candidates:
            continue
        tried_banks.append(bank_code)
        for idx, password in enumerate(candidates):
            tried_count += 1
            try:
                with pikepdf.open(file_path, password=password) as pdf:
                    return _finalize_unlocked_pdf(
                        pdf,
                        source_name=file_path.name,
                        already_unencrypted=False,
                        matched_bank_code=bank_code,
                        candidate_index=idx,
                        tried_banks=tuple(tried_banks),
                        tried_count=tried_count,
                        text_secrets=text_secrets,
                        output_path=output_path,
                        master_key_manager=master_key_manager,
                    )
            except pikepdf.PasswordError:
                continue

    return ExternalDecryptResult(
        unlocked=False,
        already_unencrypted=False,
        tried_banks=tuple(tried_banks),
        tried_count=tried_count,
        password_rule_hint=password_rule_hint,
    )


def decrypt_external_pdf(
    file_path: Path,
    bank_candidates: Sequence[tuple[str, Sequence[str]]],
    *,
    extract_text: bool = False,
    output_path: Path | None = None,
    overwrite: bool = False,
    master_key_manager: MasterKeyManager | None = None,
    password_rule_hint: str | None = None,
) -> ExternalDecryptResult:
    """Unlock *file_path* in memory using ordered ``(bank_code, candidates)`` pairs.

    Tries opening with no password first. On password failure, tries each bank's
    candidate passwords in order without ever logging or returning them. When
    ``output_path`` is set, writes Fernet ciphertext via ``write_statement_pdf``
    (ADR-0003). Extracted text is masked with the given candidates.
    """
    _validate_output_path(output_path, overwrite=overwrite)
    _ensure_pdf_exists(file_path)
    text_secrets = (
        [password for _code, candidates in bank_candidates for password in candidates]
        if extract_text
        else None
    )

    unencrypted_result = _try_open_unencrypted(
        file_path,
        text_secrets=text_secrets,
        output_path=output_path,
        master_key_manager=master_key_manager,
    )
    if unencrypted_result is not None:
        return unencrypted_result

    return _try_candidate_passwords(
        file_path,
        bank_candidates,
        text_secrets=text_secrets,
        output_path=output_path,
        master_key_manager=master_key_manager,
        password_rule_hint=password_rule_hint,
    )


async def decrypt_external_pdf_with_session(
    session: AsyncSession,
    settings: Settings,
    file_path: Path,
    *,
    bank_code: str | None = None,
    all_stored: bool = False,
    extract_text: bool = False,
    output_path: Path | None = None,
    overwrite: bool = False,
) -> ExternalDecryptResult:
    """Resolve stored bank PDF passwords from DB/env and unlock *file_path*.

    Raises:
        bank_credentials.InvalidBankCodeError: *bank_code* is invalid.
        FileExistsError: *output_path* exists and *overwrite* is False.
        FileNotFoundError: *file_path* does not exist.
        OutputPathError: *output_path* targets a protected runtime path.
        RedactionSecretsError: text is requested but a stored password is unreadable.
        ValueError: neither *bank_code* nor *all_stored* is provided.
    """
    if not bank_code and not all_stored:
        raise ValueError("Specify bank_code and/or all_stored")

    normalized_code: str | None = None
    if bank_code is not None:
        try:
            normalized_code = normalize_bank_code(bank_code)
        except ValueError as exc:
            raise bank_credentials.InvalidBankCodeError(
                "bank code 格式無效，僅允許 A-Z、0-9、_、-"
            ) from exc

    _validate_output_path(output_path, overwrite=overwrite, settings=settings)
    _ensure_pdf_exists(file_path)
    text_secrets = (
        await load_redaction_secrets(session, settings) if extract_text else None
    )

    master_key_manager = (
        settings.master_key_manager if output_path is not None else None
    )
    unencrypted_result = _try_open_unencrypted(
        file_path,
        text_secrets=text_secrets,
        output_path=output_path,
        master_key_manager=master_key_manager,
    )
    if unencrypted_result is not None:
        return unencrypted_result

    bank_candidates: list[tuple[str, tuple[str, ...]]] = []
    password_rule_hint: str | None = None
    if normalized_code is not None:
        primary_candidates = await bank_credentials.resolve_pdf_passwords(
            session, settings, normalized_code
        )
        if primary_candidates:
            bank_candidates.append((normalized_code, primary_candidates))
        raw_rule = await session.scalar(
            select(BankConfig.pdf_password_rule).where(
                BankConfig.bank_code == normalized_code
            )
        )
        if raw_rule and raw_rule.strip():
            stripped_rule = raw_rule.strip()
            if contains_sensitive_data(stripped_rule):
                logger.warning(
                    "Omitting password_rule_hint matching sensitive data pattern"
                )
            else:
                password_rule_hint = stripped_rule

    if all_stored:
        for code, candidates in await bank_credentials.resolve_all_pdf_passwords(
            session, settings
        ):
            if code != normalized_code:
                bank_candidates.append((code, candidates))

    return _try_candidate_passwords(
        file_path,
        bank_candidates,
        text_secrets=text_secrets,
        output_path=output_path,
        master_key_manager=master_key_manager,
        password_rule_hint=password_rule_hint,
    )
