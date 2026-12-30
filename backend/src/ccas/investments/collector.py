"""Broker statement collector (discover + process in memory, ADR-0007).

Privacy contract: logs, error reasons, and source summaries never include
passwords, extracted statement text, subjects, filenames, Gmail filters, or raw
exception text from Gmail, pikepdf, or the secret store.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from google.auth.exceptions import RefreshError
from rq.timeouts import BaseTimeoutException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings
from ccas.decryptor.external import extract_pdf_text, unlock_pdf_bytes
from ccas.errors import DecryptError
from ccas.ingestor.auth import GmailAuthError, load_credentials
from ccas.ingestor.gmail_client import (
    GmailAttachmentMeta,
    build_gmail_service,
    download_attachment,
    get_message,
    safe_error_label,
    search_messages,
)
from ccas.investments.config import BrokersConfig, BrokerSource
from ccas.investments.run_lock import BrokerCollectionLease
from ccas.shared.isolated import run_isolated
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.bank_credentials import resolve_pdf_passwords
from ccas.storage.investments import export_statement_text, password_ref_conflicts
from ccas.storage.models import (
    InvestmentErrorCode,
    InvestmentStatement,
    InvestmentStatementStatus,
)
from ccas.storage.paths import normalize_bank_code

logger = logging.getLogger(__name__)

_MAX_ATTACHMENT_BYTES = 30 * 1024 * 1024
_RETRYABLE_STATUSES = tuple(
    status for status in InvestmentStatementStatus if status.retryable
)
_FATAL_RUN_ERRORS = (
    BaseTimeoutException,
    asyncio.CancelledError,
    GmailAuthError,
    RefreshError,
)


class UnknownBrokerSourceError(LookupError):
    """Requested broker source is not configured or not enabled."""


class StatementNotFoundError(LookupError):
    """Requested investment statement row does not exist."""


@dataclass(frozen=True)
class CollectionResult:
    """Per-source summary returned by :func:`collect_broker_statements`."""

    source_summary: list[dict[str, Any]]

    @property
    def has_source_error(self) -> bool:
        return any(entry.get("error") is not None for entry in self.source_summary)


@dataclass(frozen=True)
class _RefCredentials:
    passwords: tuple[str, ...]
    secret_error: bool = False


@dataclass(frozen=True)
class _WorkItem:
    id: int
    source_code: str
    password_ref: str
    gmail_message_id: str
    gmail_part_id: str
    status: InvestmentStatementStatus


@dataclass(frozen=True)
class _ItemOutcome:
    status: InvestmentStatementStatus
    candidate_count: int
    error_code: InvestmentErrorCode | None = None
    error_reason: str | None = None
    page_count: int | None = None
    text: str | None = None
    skip_persist: bool = False


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _part_id_for_attachment(part: GmailAttachmentMeta) -> str:
    return part.part_id if part.part_id else f"file:{part.filename}"


def _new_source_summary(source_code: str) -> dict[str, Any]:
    return {
        "source_code": source_code,
        "found": 0,
        "new": 0,
        "skipped": 0,
        "status_counts": {},
        "error": None,
    }


def _inc_status(summary: dict[str, Any], status: InvestmentStatementStatus) -> None:
    counts: dict[str, int] = summary["status_counts"]
    key = status.value
    counts[key] = counts.get(key, 0) + 1


def _unlock_and_extract(
    data: bytes, passwords: tuple[str, ...]
) -> tuple[int, str] | None:
    unlocked = unlock_pdf_bytes(data, passwords)
    if unlocked is None:
        return None
    # Pass a fixed synthetic name so real attachment filenames never enter parser logs.
    text = extract_pdf_text(unlocked.pdf_bytes, "statement.pdf")
    return unlocked.page_count, text


def _select_sources(
    config: BrokersConfig, *, source_code: str | None
) -> list[BrokerSource]:
    enabled_sources = [source for source in config.sources if source.enabled]
    if source_code is None:
        return enabled_sources
    normalized = normalize_bank_code(source_code)
    for source in enabled_sources:
        if source.source_code == normalized:
            return [source]
    raise UnknownBrokerSourceError("Broker source is not configured or not enabled.")


async def _ensure_gmail_service(settings: Settings, cached: Any) -> Any:
    if cached is not None:
        return cached
    creds = await asyncio.to_thread(
        load_credentials,
        settings.gmail_credentials_path,
        settings.gmail_token_path,
        settings.master_key_manager,
    )
    return await asyncio.to_thread(build_gmail_service, creds)


async def _resolve_credentials_by_ref(
    session: AsyncSession,
    settings: Settings,
    sources: list[BrokerSource],
) -> dict[str, _RefCredentials]:
    resolved: dict[str, _RefCredentials] = {}
    for source in sources:
        ref = source.password_ref
        if ref in resolved:
            continue
        try:
            passwords = await resolve_pdf_passwords(session, settings, ref)
        except _FATAL_RUN_ERRORS:
            raise
        except DecryptError as exc:
            logger.warning(
                "Secret store unreadable for broker password_ref=%s (%s)",
                ref,
                safe_error_label(exc),
            )
            resolved[ref] = _RefCredentials(passwords=(), secret_error=True)
        else:
            resolved[ref] = _RefCredentials(passwords=passwords)
    return resolved


async def _insert_discovered_row(
    session: AsyncSession,
    *,
    source: BrokerSource,
    gmail_message_id: str,
    gmail_part_id: str,
    message_date: datetime | None,
    subject: str | None,
    original_filename: str | None,
    status: InvestmentStatementStatus,
    summary: dict[str, Any],
) -> tuple[bool, int]:
    """Insert a discovered row or skip duplicates. Returns (inserted, cross_source)."""
    existing_source = await session.scalar(
        select(InvestmentStatement.source_code).where(
            InvestmentStatement.gmail_message_id == gmail_message_id,
            InvestmentStatement.gmail_part_id == gmail_part_id,
        )
    )
    if existing_source is not None:
        summary["skipped"] += 1
        return False, (1 if existing_source != source.source_code else 0)

    session.add(
        InvestmentStatement(
            source_code=source.source_code,
            broker_code=source.broker_code,
            document_type=source.document_type,
            gmail_message_id=gmail_message_id,
            gmail_part_id=gmail_part_id,
            message_date=message_date,
            subject=subject,
            original_filename=original_filename,
            status=status,
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        summary["skipped"] += 1
        return False, 0
    summary["new"] += 1
    return True, 0


async def _discover_source(
    session: AsyncSession,
    source: BrokerSource,
    *,
    config: BrokersConfig,
    gmail_service: Any,
    year: int | None,
    month: int | None,
    summary: dict[str, Any],
) -> None:
    lookback = (
        source.lookback_days
        if source.lookback_days is not None
        else config.lookback_days
    )
    date_clause = PipelineOptions(year=year, month=month).gmail_date_filter(
        lookback_days=lookback
    )
    query = (
        f"{source.gmail_filter} {date_clause}" if date_clause else source.gmail_filter
    )
    partial_errors: list[str] = []
    try:
        messages = await asyncio.to_thread(
            search_messages,
            gmail_service,
            query,
            bank_code=source.source_code,
            partial_errors=partial_errors,
        )
    except _FATAL_RUN_ERRORS:
        raise
    except Exception as exc:
        label = safe_error_label(exc)
        summary["error"] = f"Gmail search failed ({label})"
        logger.warning(
            "Broker Gmail search failed for source=%s (%s)",
            source.source_code,
            label,
        )
        return

    if partial_errors:
        summary["error"] = f"Gmail search incomplete ({len(partial_errors)} error(s))"
        logger.warning(
            "Broker Gmail search incomplete for source=%s (errors=%d)",
            source.source_code,
            len(partial_errors),
        )

    cross_source_skipped = 0
    try:
        for msg in messages:
            if not msg.pdf_attachments:
                summary["found"] += 1
                inserted, cross = await _insert_discovered_row(
                    session,
                    source=source,
                    gmail_message_id=msg.message_id,
                    gmail_part_id="body",
                    message_date=msg.message_date,
                    subject=msg.subject,
                    original_filename=None,
                    status=InvestmentStatementStatus.APP_ONLY,
                    summary=summary,
                )
                cross_source_skipped += cross
                if inserted:
                    _inc_status(summary, InvestmentStatementStatus.APP_ONLY)
                continue

            for attachment in msg.pdf_attachments:
                summary["found"] += 1
                part_id = _part_id_for_attachment(attachment)
                _, cross = await _insert_discovered_row(
                    session,
                    source=source,
                    gmail_message_id=msg.message_id,
                    gmail_part_id=part_id,
                    message_date=msg.message_date,
                    subject=msg.subject,
                    original_filename=attachment.filename,
                    status=InvestmentStatementStatus.PENDING,
                    summary=summary,
                )
                cross_source_skipped += cross
    except _FATAL_RUN_ERRORS:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        label = safe_error_label(exc)
        summary["error"] = f"Database error during discovery ({label})"
        logger.warning(
            "Broker discovery database error for source=%s (%s)",
            source.source_code,
            label,
        )
        return

    if cross_source_skipped > 0:
        logger.warning(
            "Skipped duplicate broker statements across sources (count=%d)",
            cross_source_skipped,
        )


async def _record_attempt_before_gmail(
    session: AsyncSession,
    item: _WorkItem,
    *,
    candidate_count: int,
) -> bool:
    """Commit attempt counters before Gmail so an OOM kill still advances order."""
    try:
        row = await session.get(InvestmentStatement, item.id)
        if row is not None:
            row.attempt_count += 1
            row.last_attempt_at = _utcnow()
            row.candidate_count = candidate_count
            await session.commit()
    except _FATAL_RUN_ERRORS:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        logger.warning(
            "Failed to record broker attempt (statement_id=%d, error=%s)",
            item.id,
            safe_error_label(exc),
        )
        return False
    return True


async def _process_work_item(
    session: AsyncSession,
    item: _WorkItem,
    creds: _RefCredentials,
    *,
    settings: Settings,
    gmail_service_getter: Any,
) -> _ItemOutcome:
    if creds.secret_error:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=0,
            error_code=InvestmentErrorCode.SECRET_STORE_ERROR,
            error_reason="Secret store could not be read",
        )
    if not creds.passwords:
        return _ItemOutcome(
            status=InvestmentStatementStatus.PASSWORD_MISSING,
            candidate_count=0,
            error_code=InvestmentErrorCode.PASSWORD_MISSING,
            error_reason="No password configured for password_ref",
        )

    candidate_count = len(creds.passwords)
    service = await gmail_service_getter()
    if not await _record_attempt_before_gmail(
        session, item, candidate_count=candidate_count
    ):
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            skip_persist=True,
        )

    try:
        msg = await asyncio.to_thread(get_message, service, item.gmail_message_id)
    except _FATAL_RUN_ERRORS:
        raise
    except Exception as exc:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.DOWNLOAD_FAILED,
            error_reason=f"Failed to fetch Gmail message ({safe_error_label(exc)})",
        )

    attachment = next(
        (
            att
            for att in msg.pdf_attachments
            if _part_id_for_attachment(att) == item.gmail_part_id
        ),
        None,
    )
    if attachment is None:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.PART_NOT_FOUND,
            error_reason="PDF attachment part not found in message",
        )

    if attachment.size > _MAX_ATTACHMENT_BYTES:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.ATTACHMENT_TOO_LARGE,
            error_reason="PDF attachment exceeds 30 MB limit",
        )

    try:
        pdf_bytes = await asyncio.to_thread(
            download_attachment,
            service,
            item.gmail_message_id,
            attachment.attachment_id,
        )
    except _FATAL_RUN_ERRORS:
        raise
    except Exception as exc:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.DOWNLOAD_FAILED,
            error_reason=f"Failed to download PDF attachment ({safe_error_label(exc)})",
        )

    if len(pdf_bytes) > _MAX_ATTACHMENT_BYTES:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.ATTACHMENT_TOO_LARGE,
            error_reason="PDF attachment exceeds 30 MB limit",
        )

    try:
        extracted = await asyncio.wait_for(
            run_isolated(_unlock_and_extract, pdf_bytes, creds.passwords),
            timeout=settings.pdf_parse_timeout_seconds,
        )
    except _FATAL_RUN_ERRORS:
        raise
    except TimeoutError:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.TEXT_TIMEOUT,
            error_reason="PDF text extraction timed out",
        )
    except Exception as exc:
        return _ItemOutcome(
            status=InvestmentStatementStatus.FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.TEXT_EXTRACTION_FAILED,
            error_reason=f"PDF text extraction failed ({safe_error_label(exc)})",
        )

    if extracted is None:
        return _ItemOutcome(
            status=InvestmentStatementStatus.DECRYPT_FAILED,
            candidate_count=candidate_count,
            error_code=InvestmentErrorCode.PASSWORD_REJECTED,
            error_reason="Stored passwords did not unlock PDF",
        )

    page_count, text = extracted
    if not text.strip():
        return _ItemOutcome(
            status=InvestmentStatementStatus.NO_TEXT,
            candidate_count=candidate_count,
            page_count=page_count,
        )

    return _ItemOutcome(
        status=InvestmentStatementStatus.EXPORTED,
        candidate_count=candidate_count,
        page_count=page_count,
        text=text,
    )


async def _persist_item_outcome(
    session: AsyncSession,
    settings: Settings,
    item: _WorkItem,
    outcome: _ItemOutcome,
    summary: dict[str, Any],
) -> None:
    if outcome.skip_persist:
        _inc_status(summary, InvestmentStatementStatus.FAILED)
        return

    preserve_exported = (
        item.status == InvestmentStatementStatus.EXPORTED
        and outcome.status != InvestmentStatementStatus.EXPORTED
    )
    if preserve_exported:
        # Keep status, encrypted text, page/char counts, and error fields intact,
        # while still recording candidate_count (attempt counters were pre-committed).
        try:
            row = await session.get(InvestmentStatement, item.id)
            if row is not None and row.candidate_count != outcome.candidate_count:
                row.candidate_count = outcome.candidate_count
                await session.commit()
        except _FATAL_RUN_ERRORS:
            await session.rollback()
            raise
        except Exception as exc:
            await session.rollback()
            logger.warning(
                "Failed to update candidate_count for exported row "
                "(statement_id=%d, error=%s)",
                item.id,
                safe_error_label(exc),
            )
        _inc_status(summary, outcome.status)
        logger.warning(
            "Forced broker re-collection did not export; keeping exported row "
            "(statement_id=%d, outcome=%s)",
            item.id,
            outcome.error_code.value if outcome.error_code else outcome.status.value,
        )
        return

    try:
        row = await session.get(InvestmentStatement, item.id)
        if row is None:
            return
        row.candidate_count = outcome.candidate_count
        if outcome.status == InvestmentStatementStatus.EXPORTED:
            export_statement_text(
                row,
                settings.master_key_manager,
                outcome.text or "",
                page_count=outcome.page_count or 0,
            )
        elif outcome.status == InvestmentStatementStatus.NO_TEXT:
            row.status = InvestmentStatementStatus.NO_TEXT
            row.page_count = outcome.page_count
            row.text_chars = 0
            row.encrypted_text = None
            row.error_code = None
            row.error_reason = None
        else:
            row.status = outcome.status
            row.error_code = outcome.error_code
            row.error_reason = outcome.error_reason
        await session.commit()
    except _FATAL_RUN_ERRORS:
        await session.rollback()
        raise
    except Exception as exc:
        await session.rollback()
        logger.warning(
            "Failed to persist broker statement outcome (statement_id=%d, error=%s)",
            item.id,
            safe_error_label(exc),
        )
        _inc_status(summary, InvestmentStatementStatus.FAILED)
        return

    _inc_status(summary, outcome.status)


async def collect_broker_statements(
    session: AsyncSession,
    settings: Settings,
    config: BrokersConfig,
    *,
    lease: BrokerCollectionLease,
    source_code: str | None = None,
    statement_id: int | None = None,
    force: bool = False,
    year: int | None = None,
    month: int | None = None,
    gmail_service: Any = None,
    source_summary: list[dict[str, Any]] | None = None,
) -> CollectionResult:
    """Run the two-step discover + in-memory process collection.

    *lease* comes from ``hold_broker_lock`` and must still be held.
    """
    # A pipeline lease has require_held() too, so check the type first.
    if not isinstance(lease, BrokerCollectionLease):
        raise TypeError("collect_broker_statements needs a BrokerCollectionLease")
    lease.require_held()
    if force and statement_id is None:
        raise ValueError("force is only valid with statement_id")

    summary_list = source_summary if source_summary is not None else []
    cached_service = gmail_service

    async def _get_service() -> Any:
        nonlocal cached_service
        cached_service = await _ensure_gmail_service(settings, cached_service)
        return cached_service

    target_row: _WorkItem | None = None
    if statement_id is not None:
        row = await session.get(InvestmentStatement, statement_id)
        if row is None:
            raise StatementNotFoundError("Investment statement not found.")
        sources = _select_sources(config, source_code=row.source_code)
        target_row = _WorkItem(
            id=row.id,
            source_code=row.source_code,
            password_ref=sources[0].password_ref,
            gmail_message_id=row.gmail_message_id,
            gmail_part_id=row.gmail_part_id,
            status=row.status,
        )
    else:
        sources = _select_sources(config, source_code=source_code)

    summaries: dict[str, dict[str, Any]] = {}
    for source in sources:
        entry = _new_source_summary(source.source_code)
        summaries[source.source_code] = entry
        summary_list.append(entry)

    if target_row is not None and (
        target_row.status == InvestmentStatementStatus.APP_ONLY
        or (not target_row.status.retryable and not force)
    ):
        logger.info(
            "Skipping terminal broker statement (statement_id=%d)",
            target_row.id,
        )
        return CollectionResult(source_summary=summary_list)

    # Before Gmail: reject sources whose password_ref collides with any BankConfig.
    active_sources: list[BrokerSource] = []
    for source in sources:
        if await password_ref_conflicts(session, source.password_ref):
            summaries[source.source_code]["error"] = (
                "password_ref conflicts with a credit card bank code"
            )
            logger.warning(
                "Skipping broker source due to password_ref conflict (source=%s)",
                source.source_code,
            )
            continue
        active_sources.append(source)

    if not active_sources:
        return CollectionResult(source_summary=summary_list)

    credentials_by_ref = await _resolve_credentials_by_ref(
        session, settings, active_sources
    )

    # Step 1: Discover (skipped for single statement_id re-collection).
    if statement_id is None:
        for source in active_sources:
            service = await _get_service()
            await _discover_source(
                session,
                source,
                config=config,
                gmail_service=service,
                year=year,
                month=month,
                summary=summaries[source.source_code],
            )

    # Step 2: Process every retryable row (attempt_count, id) or the target row.
    if target_row is not None:
        work_items = [target_row]
    else:
        source_by_code = {source.source_code: source for source in active_sources}
        rows = (
            await session.scalars(
                select(InvestmentStatement)
                .where(
                    InvestmentStatement.source_code.in_(source_by_code),
                    InvestmentStatement.status.in_(_RETRYABLE_STATUSES),
                )
                .order_by(
                    InvestmentStatement.attempt_count.asc(),
                    InvestmentStatement.id.asc(),
                )
            )
        ).all()
        # Copy ORM values before per-item commits/rollbacks expire attributes.
        work_items = [
            _WorkItem(
                id=row.id,
                source_code=row.source_code,
                password_ref=source_by_code[row.source_code].password_ref,
                gmail_message_id=row.gmail_message_id,
                gmail_part_id=row.gmail_part_id,
                status=row.status,
            )
            for row in rows
        ]

    for item in work_items:
        outcome = await _process_work_item(
            session,
            item,
            credentials_by_ref[item.password_ref],
            settings=settings,
            gmail_service_getter=_get_service,
        )
        await _persist_item_outcome(
            session,
            settings,
            item,
            outcome,
            summaries[item.source_code],
        )

    return CollectionResult(source_summary=summary_list)
