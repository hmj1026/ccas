"""Gmail ingestion job 入口模組。

提供 run_ingestion_job() 作為單次批次處理入口，
逐一處理啟用中的銀行設定，下載 PDF 附件到 staging 區。
單筆失敗不會中止整個 batch。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings, get_settings
from ccas.ingestor.auth import load_credentials
from ccas.ingestor.credentials import resolve_bank_credential
from ccas.ingestor.fetcher import build_fetcher_registry
from ccas.ingestor.fetcher.base import (
    BankFetcher,
    CredentialsNotConfiguredError,
    FetchLinkExpiredError,
)
from ccas.ingestor.filters import should_skip_attachment
from ccas.ingestor.gmail_client import (
    GmailAttachmentMeta,
    GmailMessage,
    build_gmail_service,
    download_attachment,
    get_message,
    safe_error_label,
    search_messages,
)
from ccas.ingestor.lifecycle import (
    FetchCredentialsMissingError,
    FetchExpiredError,
    StagedSource,
    StagingDisposition,
    StagingResult,
    StagingRollbackError,
    stage_source,
)
from ccas.shared.pipeline_types import PipelineOptions
from ccas.shared.progress import NoopProgressReporter, ProgressReporter
from ccas.storage.bank_directory import active_configs
from ccas.storage.models import BankConfig, StagedAttachment

logger = logging.getLogger(__name__)

_EXPIRED_FETCH_REASON = (
    "fetch_expired: 下載連結已失效（serial_key 已被使用或超過有效期）"
)


def _missing_credentials_reason(bank_code: str, keys: tuple[str, ...]) -> str:
    names = " 與 ".join(f"{bank_code}_{key}" for key in keys)
    return (
        "fetch_credentials_missing: 請至「設定 → 登入憑證」頁面 "
        f"(/setup/login-credentials)設定 {names}。"
    )


@dataclass
class IngestionSummary:
    """單次 ingestion batch 的統計摘要。

    Attributes:
        banks_processed: 已處理的銀行數。
        messages_found: 搜尋到的候選郵件數。
        staged_count: 成功 staged 的附件數。
        skipped_count: 因 dedupe 略過的附件數。
        failed_count: 處理失敗的附件數。
        errors: 錯誤訊息清單。
    """

    banks_processed: int = 0
    messages_found: int = 0
    staged_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    errors: list[str] = field(default_factory=list)


async def _fetch_active_banks(
    session: AsyncSession,
    options: PipelineOptions | None = None,
) -> list[BankConfig]:
    return await active_configs(
        session, (options.bank_code or None) if options else None
    )


def _build_gmail_query(
    base_filter: str,
    options: PipelineOptions | None,
    *,
    lookback_days: int,
    today: date | None = None,
) -> str:
    """組合銀行的 gmail_filter 與日期篩選子句。"""
    date_clause = (options or PipelineOptions()).gmail_date_filter(
        lookback_days=lookback_days,
        today=today,
    )
    if not date_clause:
        return base_filter
    return f"{base_filter} {date_clause}"


async def _process_attachment(
    session: AsyncSession,
    service,
    bank_code: str,
    attachment: GmailAttachmentMeta,
    staging_dir: str,
    *,
    force: bool = False,
) -> StagingResult:
    """Adapt one Gmail PDF attachment to the shared statement lifecycle."""
    if should_skip_attachment(bank_code, attachment.filename):
        logger.debug(
            "附件檔名命中黑名單，跳過：%s/%s",
            bank_code,
            attachment.filename,
        )
        return StagingResult(StagingDisposition.SKIPPED)

    source = StagedSource(
        bank_code=bank_code,
        message_id=attachment.message_id,
        part_id=attachment.part_id,
        attachment_id=attachment.attachment_id,
        message_date=attachment.message_date,
        original_filename=attachment.filename,
    )

    async def acquire_pdf() -> bytes:
        return await asyncio.to_thread(
            download_attachment,
            service,
            attachment.message_id,
            attachment.attachment_id,
        )

    return await stage_source(
        session,
        staging_dir,
        source,
        acquire_pdf,
        force=force,
    )


async def _process_web_fetch(
    session: AsyncSession,
    bank_code: str,
    message: GmailMessage,
    staging_dir: str,
    settings: Settings,
    *,
    fetcher: BankFetcher | None,
    force: bool = False,
) -> StagingResult | None:
    """Adapt one web-fetch message to the shared statement lifecycle.

    ``None`` means no registered fetcher or a source message that the fetcher
    does not accept. Credentials are resolved lazily inside the acquisition
    callback, after the lifecycle has confirmed that this item needs fetching.
    """
    if fetcher is None:
        return None

    html_body = message.html_body
    assert html_body is not None  # noqa: S101
    if not fetcher.can_fetch(html_body):
        return None

    synthetic_attachment_id = f"web_fetch_{message.message_id}"
    synthetic_part_id = f"web:{message.message_id}"
    staged_filename = f"{bank_code}_{message.message_id}.pdf"
    source = StagedSource(
        bank_code=bank_code,
        message_id=message.message_id,
        part_id=synthetic_part_id,
        attachment_id=synthetic_attachment_id,
        message_date=message.message_date,
        original_filename=staged_filename,
        source_type="web_fetch",
    )

    async def acquire_pdf() -> bytes:
        credentials = {
            key.lower(): await resolve_bank_credential(
                session, settings, bank_code, key
            )
            or ""
            for key in fetcher.required_credential_keys
        }
        try:
            return await asyncio.to_thread(
                fetcher.fetch_pdf,
                html_body,
                credentials,
            )
        except CredentialsNotConfiguredError as error:
            raise FetchCredentialsMissingError(
                str(error),
                error_reason=_missing_credentials_reason(
                    bank_code, fetcher.required_credential_keys
                ),
            ) from error
        except FetchLinkExpiredError as error:
            raise FetchExpiredError(
                str(error), error_reason=_EXPIRED_FETCH_REASON
            ) from error

    return await stage_source(
        session,
        staging_dir,
        source,
        acquire_pdf,
        force=force,
    )


def _record_staging_result(
    summary: IngestionSummary,
    result: StagingResult | None,
) -> None:
    if result is None:
        return
    if result.disposition == StagingDisposition.STAGED:
        summary.staged_count += 1
    elif result.disposition == StagingDisposition.SKIPPED:
        summary.skipped_count += 1
    else:
        summary.failed_count += 1
        if result.error_message:
            summary.errors.append(result.error_message)


async def run_ingestion_job(
    session: AsyncSession,
    options: PipelineOptions | None = None,
    reporter: ProgressReporter | None = None,
    *,
    fetcher_lookup: Callable[[str], BankFetcher | None] | None = None,
) -> IngestionSummary:
    """執行單次 Gmail ingestion batch。

    流程：
    1. 載入 Gmail OAuth 憑證並建立 API service
    2. 查詢所有啟用中且具有 gmail_filter 的 BankConfig
    3. 對每家銀行搜尋候選郵件並處理 PDF 附件
    4. 回傳統計摘要

    Args:
        session: 非同步 DB Session（由呼叫端注入）。
        options: Pipeline 執行參數（可選）。
        fetcher_lookup: 依銀行代碼查找網銀帳單來源，預設使用正式註冊表。
        reporter: 進度回報（pipeline-operations-center §3A.1）。``None`` 時走
            NoopProgressReporter。Ingest 為三層 nested loop（bank → message
            → attachment），Gmail 搜尋發生在外層 loop 內、無法在進入前
            pre-flatten。採 spec D11 「per-bank reset」方案：每銀行 Gmail
            搜尋完成後 emit 一次 ``stage_started("ingest", total=bank_total)``
            重置 processed 與 total，前端容忍跨 bank 的 total 變動。

    Returns:
        IngestionSummary 統計摘要。

    Raises:
        GmailAuthError: Gmail 驗證失敗時拋出（整個 job 無法繼續）。
    """
    if reporter is None:
        reporter = NoopProgressReporter()

    settings = get_settings()
    summary = IngestionSummary()

    credentials = await asyncio.to_thread(
        load_credentials,
        settings.gmail_credentials_path,
        settings.gmail_token_path,
    )
    service = await asyncio.to_thread(build_gmail_service, credentials)

    if options is not None and options.attachment_id is not None:
        await reporter.stage_started("ingest", total=1)
        await _ingest_single_attachment(
            session,
            service,
            options.attachment_id,
            summary,
            settings,
            fetcher_lookup=fetcher_lookup or build_fetcher_registry().get,
        )
        await reporter.stage_item_done("ingest", processed=1)
        return summary

    active_banks = await _fetch_active_banks(session, options)
    if not active_banks:
        msg = (
            "[Ingest] 未找到任何啟用的銀行設定。"
            "請先執行 python -m ccas.tools.bank_configs --apply 初始化銀行設定。"
        )
        logger.warning(msg)
        summary.errors.append(msg)
        await reporter.stage_started("ingest", total=0)
        return summary

    force = options.force if options else False
    if fetcher_lookup is None:
        fetcher_lookup = build_fetcher_registry().get
    missing_credentials_warnings: set[str] = set()
    # Copy every ORM-backed config value before item commits/rollbacks can
    # expire BankConfig instances. Later banks must remain processable after
    # an earlier item's transaction fails.
    bank_sources = tuple((bank.bank_code, bank.gmail_filter) for bank in active_banks)

    for bank_code, gmail_filter in bank_sources:
        summary.banks_processed += 1

        gmail_query = _build_gmail_query(
            gmail_filter,
            options,
            lookback_days=settings.ingest_lookback_days,
        )

        try:
            # summary.errors is mutated inside the worker thread; safe because
            # the per-bank loop is sequential and we await this call (no other
            # coroutine touches summary.errors during the thread's window).
            messages = await asyncio.to_thread(
                search_messages,
                service,
                gmail_query,
                bank_code=bank_code,
                partial_errors=summary.errors,
            )
        except Exception as exc:
            error_msg = f"銀行 {bank_code} Gmail 搜尋失敗: {exc}"
            summary.errors.append(error_msg)
            logger.error(error_msg, exc_info=True)
            continue

        summary.messages_found += len(messages)

        # Per-bank flatten: count items the inner loop will actually process.
        bank_total = sum(
            len(msg.pdf_attachments)
            if msg.pdf_attachments
            else (1 if msg.html_body is not None else 0)
            for msg in messages
        )
        await reporter.stage_started("ingest", total=bank_total)
        bank_processed = 0

        for message in messages:
            if message.pdf_attachments:
                for attachment in message.pdf_attachments:
                    try:
                        result = await _process_attachment(
                            session,
                            service,
                            bank_code,
                            attachment,
                            settings.staging_dir,
                            force=force,
                        )
                        _record_staging_result(summary, result)
                    except StagingRollbackError:
                        raise
                    except Exception as exc:
                        try:
                            await session.rollback()
                        except Exception as rollback_error:
                            logger.exception("ingest rollback failed")
                            raise StagingRollbackError(
                                "ingest item rollback failed"
                            ) from rollback_error
                        error_msg = (
                            f"附件處理失敗 ({bank_code}/{attachment.filename}): {exc}"
                        )
                        summary.failed_count += 1
                        summary.errors.append(error_msg)
                        logger.exception(
                            "ingest item failed unexpectedly (%s/%s); rolled "
                            "back, continuing",
                            bank_code,
                            attachment.filename,
                        )
                    finally:
                        bank_processed += 1
                        # Progress reporting is pure UI and non-business-
                        # critical: a reporter failure must not abort the loop
                        # or roll back the already-committed item. Swallow-with-
                        # log is deliberate here (logged, so not a silent
                        # failure).
                        try:
                            await reporter.stage_item_done(
                                "ingest", processed=bank_processed
                            )
                        except Exception:
                            logger.warning(
                                "ingest progress reporting failed "
                                "(processed=%d); continuing",
                                bank_processed,
                                exc_info=True,
                            )
            elif message.html_body is not None:
                try:
                    result = await _process_web_fetch(
                        session,
                        bank_code,
                        message,
                        settings.staging_dir,
                        settings,
                        fetcher=fetcher_lookup(bank_code),
                        force=force,
                    )
                    if (
                        result is not None
                        and result.warning_message is not None
                        and bank_code not in missing_credentials_warnings
                    ):
                        logger.warning("%s", result.warning_message)
                        missing_credentials_warnings.add(bank_code)
                    _record_staging_result(summary, result)
                except StagingRollbackError:
                    raise
                except Exception as exc:
                    try:
                        await session.rollback()
                    except Exception as rollback_error:
                        logger.exception("ingest rollback failed")
                        raise StagingRollbackError(
                            "ingest web-fetch rollback failed"
                        ) from rollback_error
                    error_msg = (
                        f"Web-fetch 處理失敗 ({bank_code}/{message.message_id}): {exc}"
                    )
                    summary.failed_count += 1
                    summary.errors.append(error_msg)
                    logger.exception(
                        "ingest web-fetch item failed unexpectedly (%s/%s); "
                        "rolled back, continuing",
                        bank_code,
                        message.message_id,
                    )
                finally:
                    bank_processed += 1
                    # Same rationale as above: progress reporting failures are
                    # logged but never abort the already-committed item.
                    try:
                        await reporter.stage_item_done(
                            "ingest", processed=bank_processed
                        )
                    except Exception:
                        logger.warning(
                            "ingest progress reporting failed "
                            "(processed=%d); continuing",
                            bank_processed,
                            exc_info=True,
                        )

    # Each source lifecycle owns its per-item commit; no batch transaction remains.
    logger.info(
        "Ingestion 完成：%d 銀行, %d 郵件, %d staged, %d skipped, %d failed",
        summary.banks_processed,
        summary.messages_found,
        summary.staged_count,
        summary.skipped_count,
        summary.failed_count,
    )

    return summary


async def _ingest_single_attachment(
    session: AsyncSession,
    service,
    attachment_id: int,
    summary: IngestionSummary,
    settings: Settings,
    *,
    fetcher_lookup: Callable[[str], BankFetcher | None],
) -> None:
    def fail(msg: str) -> None:
        summary.failed_count += 1
        summary.errors.append(msg)
        logger.error(msg)

    record = await session.get(StagedAttachment, attachment_id)
    if record is None:
        fail(f"單筆重試失敗：找不到帳單附件 id={attachment_id}")
        return
    if record.ignored_at is not None:
        fail(f"單筆重試失敗：帳單附件已忽略 id={attachment_id}")
        return
    bank_code, message_id, part_id = (
        record.bank_code,
        record.gmail_message_id,
        record.gmail_part_id,
    )
    filename, source_type = record.original_filename, record.source_type
    summary.banks_processed = 1
    prefix = f"單筆重試失敗 ({bank_code}/{filename})"
    try:
        message = await asyncio.to_thread(get_message, service, message_id)
    except Exception as exc:
        fail(f"{prefix}：無法讀取來源信件 ({safe_error_label(exc)})")
        return
    summary.messages_found = 1
    try:
        if source_type == "attachment":
            matches = [
                a
                for a in message.pdf_attachments
                if (a.part_id == part_id if part_id else a.filename == filename)
            ]
            if not matches:
                fail(f"{prefix}：來源信件中找不到這份附件")
                return
            if len(matches) > 1:
                fail(f"{prefix}：來源信件中有 {len(matches)} 份同名附件，無法判定")
                return
            result = await _process_attachment(
                session,
                service,
                bank_code,
                matches[0],
                settings.staging_dir,
                force=True,
            )
        else:
            result = None
            if message.html_body is not None:
                result = await _process_web_fetch(
                    session,
                    bank_code,
                    message,
                    settings.staging_dir,
                    settings,
                    fetcher=fetcher_lookup(bank_code),
                    force=True,
                )
            if result is None:
                fail(f"{prefix}：來源信件沒有可下載的帳單連結")
                return
            if result.warning_message is not None:
                logger.warning("%s", result.warning_message)
    except StagingRollbackError:
        raise
    except Exception as exc:
        try:
            await session.rollback()
        except Exception as rollback_error:
            logger.exception("ingest rollback failed")
            raise StagingRollbackError(
                "ingest item rollback failed"
            ) from rollback_error
        fail(f"{prefix}: {exc}")
        return
    _record_staging_result(summary, result)
