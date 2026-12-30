"""Durable staging lifecycle shared by statement source adapters."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.ingestor.staging import (
    backfill_part_id,
    create_staged_record,
    delete_staged_record,
    find_existing_staged,
    update_staged_record_failure,
)
from ccas.storage.atomic import atomic_write_bytes
from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
from ccas.storage.paths import (
    build_staged_path,
    resolve_staged_path,
    staged_path_for_storage,
)
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)


class StagingDisposition(StrEnum):
    """Durable result of processing one source item."""

    STAGED = "staged"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class StagedSource:
    """Source-independent identity and record fields for one statement PDF."""

    bank_code: str
    message_id: str
    part_id: str
    attachment_id: str
    message_date: datetime
    original_filename: str
    source_type: Literal["attachment", "web_fetch"] = "attachment"


@dataclass(frozen=True, slots=True)
class StagingResult:
    """Outcome returned only after the database lifecycle has settled."""

    disposition: StagingDisposition
    error_message: str | None = None
    warning_message: str | None = None


class FetchExpiredError(Exception):
    """A web-fetch adapter identified a permanently expired statement link."""

    def __init__(self, message: str, *, error_reason: str) -> None:
        super().__init__(message)
        self.error_reason = error_reason


class FetchCredentialsMissingError(Exception):
    """A source cannot be fetched until its credentials are configured."""

    def __init__(self, message: str, *, error_reason: str) -> None:
        super().__init__(message)
        self.error_reason = error_reason


class StagingRollbackError(RuntimeError):
    """A source transaction could not be rolled back safely."""


PdfAcquirer = Callable[[], Awaitable[bytes]]


def _failure_message(source: StagedSource, error: Exception) -> str:
    if source.source_type == "web_fetch":
        return f"Web-fetch 失敗 ({source.bank_code}/{source.message_id}): {error}"
    return f"附件下載失敗 ({source.bank_code}/{source.original_filename}): {error}"


async def _rollback(session: AsyncSession, *, context: str) -> None:
    try:
        await session.rollback()
    except Exception as error:
        logger.exception("ingestion rollback failed (%s)", context)
        raise StagingRollbackError(f"ingestion rollback failed ({context})") from error


async def _find_source_row(
    session: AsyncSession, source: StagedSource
) -> StagedAttachment | None:
    return await find_existing_staged(
        session,
        source.message_id,
        source.part_id,
        source.original_filename,
    )


def _log_ignored(source: StagedSource) -> None:
    logger.info(
        "附件在取得期間已被忽略，不更動：%s/%s",
        source.message_id,
        source.attachment_id,
    )


def _has_staged_file(staging_dir: str, row: StagedAttachment) -> bool:
    if not row.staged_path:
        return False
    try:
        return resolve_staged_path(staging_dir, row.staged_path).is_file()
    except ValueError:
        return False


async def _persist_acquisition_failure(
    session: AsyncSession,
    staging_dir: str,
    source: StagedSource,
    error: Exception,
    *,
    status: StagedAttachmentStatus,
    error_reason: str,
) -> StagingResult:
    message = _failure_message(source, error)
    try:
        async with write_transaction(session):
            current = await _find_source_row(session, source)
            if current is not None and current.ignored_at is not None:
                _log_ignored(source)
                return StagingResult(StagingDisposition.SKIPPED)
            # The link works once, so the file from that one time is all there is.
            reuses_file = (
                status == StagedAttachmentStatus.FETCH_EXPIRED
                and current is not None
                and _has_staged_file(staging_dir, current)
            )
            if current is not None and reuses_file:
                current.status = StagedAttachmentStatus.STAGED
                current.error_reason = None
            elif current is None:
                await create_staged_record(
                    session,
                    bank_code=source.bank_code,
                    message_id=source.message_id,
                    attachment_id=source.attachment_id,
                    message_date=source.message_date,
                    original_filename=source.original_filename,
                    staged_path=None,
                    status=status,
                    error_reason=error_reason,
                    source_type=source.source_type,
                    part_id=source.part_id,
                )
            else:
                await update_staged_record_failure(
                    session,
                    current,
                    status=status,
                    error_reason=error_reason,
                )
    except Exception as persist_error:
        await _rollback(session, context="persisting acquisition failure")
        combined_message = (
            f"{message}; failure state could not be persisted: {persist_error}"
        )
        logger.error(combined_message, exc_info=True)
        return StagingResult(StagingDisposition.FAILED, combined_message)

    if reuses_file:
        logger.info(
            "下載連結已失效，改用先前下載的檔案：%s/%s",
            source.bank_code,
            source.message_id,
        )
        return StagingResult(StagingDisposition.STAGED)

    if status == StagedAttachmentStatus.FETCH_EXPIRED:
        logger.warning(message)
        return StagingResult(StagingDisposition.SKIPPED)

    if status == StagedAttachmentStatus.FETCH_CREDENTIALS_MISSING:
        return StagingResult(
            StagingDisposition.SKIPPED,
            warning_message=error_reason,
        )

    logger.error(message, exc_info=(type(error), error, error.__traceback__))
    return StagingResult(StagingDisposition.FAILED, message)


async def cleanup_staged_file(staging_dir: str, staged_path: str | None) -> None:
    """Remove one safely resolved, no-longer-referenced staged file."""
    if not staged_path:
        return
    try:
        path = resolve_staged_path(staging_dir, staged_path)
    except ValueError:
        logger.warning("staged_path 逃逸 staging 根目錄，跳過刪除：%s", staged_path)
        return
    if path.exists():
        await asyncio.to_thread(path.unlink)
        logger.debug("已刪除舊 staging 檔案：%s", staged_path)


def _same_staged_file(
    staging_dir: str,
    old_staged_path: str | None,
    new_staged_path: str,
) -> bool:
    if old_staged_path is None:
        return False
    try:
        return resolve_staged_path(staging_dir, old_staged_path) == resolve_staged_path(
            staging_dir, new_staged_path
        )
    except ValueError:
        # Equal stored values are still the same reference even if a legacy
        # path is invalid; cleanup will independently reject unsafe paths.
        return old_staged_path == new_staged_path


async def stage_source(
    session: AsyncSession,
    staging_dir: str,
    source: StagedSource,
    acquire_pdf: PdfAcquirer,
    *,
    force: bool = False,
) -> StagingResult:
    """Own dedupe, acquisition, atomic write, persistence and old-file cleanup.

    Source adapters supply immutable statement metadata and one lazy PDF
    acquirer. The returned disposition is ``staged`` only after the record
    commit succeeds. A persistence failure always rolls back before returning
    and is never followed by an attempt to create a failure row in that
    transaction.

    The download runs outside any transaction. The row is then read again under
    the write lock: an attachment the user ignored meanwhile keeps its file and
    row.
    """
    try:
        existing = await _find_source_row(session, source)
    except Exception as error:
        await _rollback(session, context="looking up staged source")
        message = _failure_message(source, error)
        logger.error(message, exc_info=(type(error), error, error.__traceback__))
        return StagingResult(StagingDisposition.FAILED, message)

    if existing is not None:
        is_failed_retry = existing.status in (
            StagedAttachmentStatus.FAILED,
            StagedAttachmentStatus.FETCH_CREDENTIALS_MISSING,
        )
        is_ignored = existing.ignored_at is not None
        if is_ignored or (not force and not is_failed_retry):
            try:
                # Most items need no write, so only a legacy row takes the lock.
                if source.part_id and existing.gmail_part_id is None:
                    async with write_transaction(session):
                        current = await _find_source_row(session, source)
                        if current is not None:
                            await backfill_part_id(session, current, source.part_id)
            except Exception as error:
                await _rollback(session, context="backfilling staged source")
                message = _failure_message(source, error)
                logger.error(
                    message,
                    exc_info=(type(error), error, error.__traceback__),
                )
                return StagingResult(StagingDisposition.FAILED, message)

            logger.debug(
                "略過已忽略的附件：%s/%s" if is_ignored else "略過已存在的附件：%s/%s",
                source.message_id,
                source.attachment_id,
            )
            return StagingResult(StagingDisposition.SKIPPED)

        if is_failed_retry:
            logger.info(
                "自動重試附件（status=%s）：%s/%s",
                existing.status,
                source.message_id,
                source.attachment_id,
            )
        else:
            logger.info(
                "Force 模式：重新處理 %s/%s",
                source.message_id,
                source.attachment_id,
            )

    try:
        pdf_bytes = await acquire_pdf()
    except FetchExpiredError as error:
        return await _persist_acquisition_failure(
            session,
            staging_dir,
            source,
            error,
            status=StagedAttachmentStatus.FETCH_EXPIRED,
            error_reason=error.error_reason,
        )
    except FetchCredentialsMissingError as error:
        return await _persist_acquisition_failure(
            session,
            staging_dir,
            source,
            error,
            status=StagedAttachmentStatus.FETCH_CREDENTIALS_MISSING,
            error_reason=error.error_reason,
        )
    except SQLAlchemyError as error:
        # Acquisition adapters may read credentials from the same session.
        # A database error can leave that transaction unusable, so settle it
        # before returning and do not attempt to persist a failure row through
        # the failed transaction.
        await _rollback(session, context="acquiring staged source")
        message = _failure_message(source, error)
        logger.error(message, exc_info=(type(error), error, error.__traceback__))
        return StagingResult(StagingDisposition.FAILED, message)
    except Exception as error:
        return await _persist_acquisition_failure(
            session,
            staging_dir,
            source,
            error,
            status=StagedAttachmentStatus.FAILED,
            error_reason=str(error),
        )

    write_error: Exception | None = None
    old_staged_path: str | None = None
    # Both are set on every path that reaches their use after the transaction.
    staged_path = None
    new_staged_path = ""
    try:
        async with write_transaction(session):
            current = await _find_source_row(session, source)
            if current is not None and current.ignored_at is not None:
                _log_ignored(source)
                return StagingResult(StagingDisposition.SKIPPED)
            old_staged_path = current.staged_path if current is not None else None
            # A quick local write, inside the lock so the file and row agree.
            try:
                staged_path = build_staged_path(
                    staging_dir,
                    source.bank_code,
                    source.message_id,
                    source.original_filename,
                )
                await asyncio.to_thread(
                    staged_path.parent.mkdir,
                    parents=True,
                    exist_ok=True,
                )
                await asyncio.to_thread(atomic_write_bytes, staged_path, pdf_bytes)
                new_staged_path = staged_path_for_storage(staging_dir, staged_path)
            except Exception as error:
                write_error = error
            else:
                # The id stays: a retry of this one attachment finds it by id.
                record_id = current.id if current is not None else None
                if current is not None:
                    await delete_staged_record(session, current)
                await create_staged_record(
                    session,
                    bank_code=source.bank_code,
                    message_id=source.message_id,
                    attachment_id=source.attachment_id,
                    message_date=source.message_date,
                    original_filename=source.original_filename,
                    staged_path=new_staged_path,
                    status=StagedAttachmentStatus.STAGED,
                    source_type=source.source_type,
                    part_id=source.part_id,
                    record_id=record_id,
                )
    except Exception as error:
        await _rollback(session, context="committing staged source")
        message = _failure_message(source, error)
        logger.error(message, exc_info=(type(error), error, error.__traceback__))
        return StagingResult(StagingDisposition.FAILED, message)

    if write_error is not None:
        return await _persist_acquisition_failure(
            session,
            staging_dir,
            source,
            write_error,
            status=StagedAttachmentStatus.FAILED,
            error_reason=str(write_error),
        )

    if old_staged_path and not _same_staged_file(
        staging_dir,
        old_staged_path,
        new_staged_path,
    ):
        try:
            await cleanup_staged_file(staging_dir, old_staged_path)
        except Exception:
            logger.warning(
                "ingest old-file cleanup failed (%s); orphan left on disk, "
                "DB is consistent",
                old_staged_path,
                exc_info=True,
            )

    logger.info(
        "已 staged 附件：%s -> %s",
        source.original_filename,
        staged_path,
    )
    return StagingResult(StagingDisposition.STAGED)
