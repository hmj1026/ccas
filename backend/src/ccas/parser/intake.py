"""批次解析附件，逐筆儲存帳單與解析狀態。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import assert_never

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.parser import staging
from ccas.parser.base import BankParser, InMemoryPdf, PdfInput
from ccas.parser.candidate_gate import (
    Accepted,
    LlmReferencePort,
    OcrFallbackPort,
    OcrFallbackResult,
    Rejected,
    ZeroBalance,
    parse_rules,
    select_candidate,
)
from ccas.parser.ocr import OcrFailure, ocr_statement_pdf, parse_ocr_text
from ccas.parser.pages import open_statement_pages
from ccas.parser.registry import ParserNotFoundError, _ParserRegistry, registry
from ccas.parser.result import StatementWriteOutcome
from ccas.shared.attachment_persistence import (
    attachment_write,
    persist_attachment_batch,
)
from ccas.shared.isolated import IsolatedCallError, run_isolated
from ccas.shared.pipeline_types import PipelineOptions
from ccas.shared.progress import NoopProgressReporter, ProgressReporter
from ccas.storage.models import BankConfig, StagedAttachment, StagedAttachmentStatus
from ccas.storage.paths import resolve_staged_path, staged_path_for_storage
from ccas.storage.secrets import MasterKeyManager, MasterKeyMismatchError
from ccas.storage.statement_pdfs import read_statement_pdf

logger = logging.getLogger(__name__)


@dataclass
class ParseSummary:
    """單次解析 batch 的統計摘要。

    Attributes:
        parsed_count: 成功解析並建立帳單的數量。
        skipped_count: 已完成解析或帳單已存在而略過的數量。
        failed_count: 解析失敗的數量。
        errors: 錯誤訊息清單。
    """

    parsed_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    errors: list[str] = field(default_factory=list)


OCR_UNAVAILABLE_REASON = "OCR 不可用：未安裝 tesseract"
OCR_FAILED_REASON = "OCR 執行失敗"
OCR_NO_TEXT_REASON = "OCR 未產出文字"


class _DefaultOcrFallback:
    async def parse(
        self, pdf_path: PdfInput, candidates: Sequence[BankParser]
    ) -> OcrFallbackResult:
        outcome = await run_isolated(ocr_statement_pdf, pdf_path)
        if outcome.failure == OcrFailure.UNAVAILABLE:
            return OcrFallbackResult(None, error=OCR_UNAVAILABLE_REASON)
        if outcome.failure == OcrFailure.FAILED:
            return OcrFallbackResult(None, error=OCR_FAILED_REASON)
        text = outcome.text
        if not text:
            return OcrFallbackResult(None, error=OCR_NO_TEXT_REASON)

        generic_result = (
            parse_ocr_text(text, candidates[0].bank_code) if candidates else None
        )
        if generic_result is not None:
            return OcrFallbackResult(generic_result, text=text)

        return OcrFallbackResult(None, text=text, error="OCR 文字無法形成帳單候選")


# OCR 逐頁辨識掃描帳單，耗時遠高於規則解析，故另給較寬的上限。
_FALLBACK_TIMEOUT_MULTIPLIER = 5


@dataclass
class ParserIntake:
    staging_root: str
    master_key_manager: MasterKeyManager
    timeout: float
    registry: _ParserRegistry = field(default_factory=lambda: registry)
    ocr_fallback: OcrFallbackPort = field(default_factory=_DefaultOcrFallback)
    llm_reference: LlmReferencePort | None = None
    llm_enabled: bool = False

    async def _evaluate_pdf(
        self,
        pdf: InMemoryPdf,
        pdf_filename: str,
        bank_code: str,
        candidates: Sequence[BankParser],
    ) -> Accepted | Rejected | ZeroBalance:
        # 規則解析與 OCR/LLM fallback 各有逾時；逾時會取消 run_isolated，
        # 連同 tesseract 終止子行程，批次再繼續下一筆。
        rules = await asyncio.wait_for(
            run_isolated(
                parse_rules,
                candidates,
                pdf,
                open_pages=open_statement_pages,
                pdf_filename=pdf_filename,
            ),
            timeout=self.timeout,
        )
        return await asyncio.wait_for(
            select_candidate(
                rules,
                pdf=pdf,
                pdf_filename=pdf_filename,
                bank_code=bank_code,
                candidates=candidates,
                ocr=self.ocr_fallback,
                llm=self.llm_reference,
                llm_enabled=lambda: self.llm_enabled,
            ),
            timeout=self.timeout * _FALLBACK_TIMEOUT_MULTIPLIER,
        )

    async def process_one(
        self,
        session: AsyncSession,
        attachment: StagedAttachment,
        summary: ParseSummary,
        active_version: str | None,
        *,
        force: bool = False,
    ) -> None:
        """處理單一附件的解析。

        ``active_version`` 由呼叫端的 per-bank 快取預先載入後傳入（避免每筆
        附件重複查詢 ``bank_configs``）。``None`` 表示該銀行無設定。
        """
        bank_code = attachment.bank_code
        raw_path = attachment.staged_path
        pdf_filename = attachment.original_filename or "unknown"
        original_filename = attachment.original_filename
        # 解析期間使用者可能忽略附件；寫入前與挑選時的狀態比對。
        attachment_id = attachment.id
        was_ignored = attachment.ignored_at is not None

        async def save(status: StagedAttachmentStatus, error_reason: str) -> bool:
            async with attachment_write(
                session, attachment_id, was_ignored=was_ignored
            ) as current:
                if current is None:
                    summary.skipped_count += 1
                    return False
                await staging.update_attachment_status(
                    session, current, status=status, error_reason=error_reason
                )
            return True

        async def fail(
            message: str,
            *,
            detail: str | None = None,
            error_type: str | None = None,
            cause: Exception | None = None,
        ) -> None:
            if not await save(StagedAttachmentStatus.PARSE_FAILED, detail or message):
                return
            summary.failed_count += 1
            summary.errors.append(message)
            logger.error(
                f"staged PDF master.key 不匹配: bank_code={bank_code} "
                f"pdf={pdf_filename}"
                if isinstance(cause, MasterKeyMismatchError)
                else message,
                exc_info=cause,
                extra={
                    "pdf": pdf_filename,
                    "bank_code": bank_code,
                    "pdf_filename": pdf_filename,
                    "error_type": error_type,
                    "error_detail": detail,
                },
            )

        if raw_path is None:
            return await fail(f"缺少 staged_path，無法解析：bank_code={bank_code}")
        try:
            staged_path = resolve_staged_path(self.staging_root, raw_path)
        except ValueError:
            return await fail(
                f"staged_path 逃逸 staging 根目錄："
                f"bank_code={bank_code}, path={raw_path}"
            )
        try:
            candidates = self.registry.resolve(bank_code, active_version)
        except ParserNotFoundError:
            return await fail(f"找不到 parser：bank_code={bank_code}")

        try:
            pdf_bytes = await asyncio.to_thread(
                read_statement_pdf,
                staged_path,
                self.master_key_manager,
            )
        except MasterKeyMismatchError as exc:
            return await fail(str(exc), cause=exc)
        except Exception as exc:
            if (
                isinstance(exc, FileNotFoundError)
                and attachment.status == StagedAttachmentStatus.PARSED
            ):
                summary.skipped_count += 1
                logger.warning(
                    "staging 檔缺失，未重解析：bank_code=%s attachment_id=%s status=%s",
                    bank_code,
                    attachment.id,
                    attachment.status,
                )
                return
            return await fail(
                f"讀取 staged PDF 失敗：bank_code={bank_code}, path={raw_path}: {exc}",
                cause=exc,
            )

        try:
            verdict = await self._evaluate_pdf(
                InMemoryPdf(pdf_bytes, staged_path.name),
                pdf_filename,
                bank_code,
                candidates,
            )
        except TimeoutError:
            return await fail(
                f"PDF 解析逾時 (>{self.timeout:.0f}s)，"
                f"疑似毒藥 PDF: {bank_code}/{pdf_filename}",
                error_type="ParseTimeout",
            )
        except IsolatedCallError as exc:
            return await fail(
                f"PDF 解析子行程異常結束: {bank_code}/{pdf_filename}: {exc}",
                error_type="ParseProcessDied",
            )

        if isinstance(verdict, ZeroBalance):
            error_detail = verdict.reason
            if await save(StagedAttachmentStatus.PARSE_SKIPPED, error_detail):
                summary.skipped_count += 1
                logger.info(
                    "略過零額歷史帳單: bank_code=%s pdf=%s detail=%s",
                    bank_code,
                    pdf_filename,
                    error_detail,
                )
            return
        if isinstance(verdict, Rejected):
            return await fail(
                f"所有 parser 皆失敗，所有解析路徑皆失敗 "
                f"({bank_code}/{pdf_filename}): {verdict.reason}",
                detail=verdict.reason,
                error_type="AllParsersFailed",
            )
        if isinstance(verdict, Accepted):
            parse_result = verdict.candidate
        else:
            assert_never(verdict)
        stored_file_path = staged_path_for_storage(self.staging_root, staged_path)
        async with attachment_write(
            session, attachment_id, was_ignored=was_ignored
        ) as current:
            if current is None:
                summary.skipped_count += 1
                return
            outcome = await staging.write_parsed_statement(
                session,
                current,
                parse_result,
                file_path=stored_file_path,
                force=force,
            )
        if outcome is StatementWriteOutcome.SKIPPED:
            summary.skipped_count += 1
            logger.info(
                "帳單已存在，略過：%s/%s",
                parse_result.bank_code,
                parse_result.billing_month,
            )
            return
        if outcome is StatementWriteOutcome.REBUILT:
            logger.info(
                "Force 模式：已刪除舊帳單並重新寫入 %s/%s",
                parse_result.bank_code,
                parse_result.billing_month,
            )

        summary.parsed_count += 1
        logger.info(
            "解析成功：%s/%s (%s)",
            bank_code,
            original_filename,
            parse_result.billing_month,
        )

    async def run(
        self,
        session: AsyncSession,
        options: PipelineOptions | None = None,
        reporter: ProgressReporter | None = None,
    ) -> ParseSummary:
        """執行單次批次 PDF 解析。

        流程：
        1. 查詢所有狀態為 decrypted 的附件
        2. 逐一嘗試解析，建立帳單與交易記錄
        3. 單筆失敗不中止整個批次
        4. 回傳統計摘要

        Args:
            session: 非同步 DB Session（由呼叫端注入）。
            options: Pipeline 執行參數（可選）。

        Returns:
            ParseSummary 統計摘要。
        """
        if reporter is None:
            reporter = NoopProgressReporter()

        summary = ParseSummary()
        force = options.force if options else False

        attachments = await staging.fetch_parseable_attachments(session, options)
        await reporter.stage_started("parse", total=len(attachments))
        if not attachments:
            logger.info("沒有待解析的附件，跳過 parsing")
            return summary

        # Load all distinct bank_codes' active_parser_version in a single query
        # instead of issuing one bank_configs query per bank.
        distinct_bank_codes = sorted({a.bank_code for a in attachments}, key=str)
        rows = (
            await session.execute(
                select(BankConfig.bank_code, BankConfig.active_parser_version).where(
                    BankConfig.bank_code.in_(distinct_bank_codes)
                )
            )
        ).all()
        active_version_cache: dict[str, str | None] = {
            bank_code: active_version for bank_code, active_version in rows
        }

        async def process(attachment: StagedAttachment) -> ParseSummary:
            item = ParseSummary()
            await self.process_one(
                session,
                attachment,
                item,
                active_version_cache.get(attachment.bank_code),
                force=force,
            )
            return item

        async def record_failure(attachment: StagedAttachment, message: str) -> None:
            async with attachment_write(
                session,
                attachment.id,
                was_ignored=attachment.ignored_at is not None,
            ) as current:
                if current is not None:
                    await staging.update_attachment_status(
                        session,
                        current,
                        status=StagedAttachmentStatus.PARSE_FAILED,
                        error_reason=message,
                    )

        def skip() -> None:
            summary.skipped_count += 1

        def accept(item: ParseSummary) -> None:
            summary.parsed_count += item.parsed_count
            summary.skipped_count += item.skipped_count
            summary.failed_count += item.failed_count
            summary.errors.extend(item.errors)

        persistence_failures = await persist_attachment_batch(
            session,
            attachments,
            "parse",
            reporter,
            process=process,
            record_failure=record_failure,
            accept=accept,
            skip=skip,
            errors=summary.errors,
        )
        summary.failed_count += persistence_failures

        logger.info(
            "Parsing 完成：%d 解析, %d 略過, %d 失敗",
            summary.parsed_count,
            summary.skipped_count,
            summary.failed_count,
        )

        return summary


def build_parser_intake() -> ParserIntake:
    """建立 production ``ParserIntake``。"""
    from ccas.parser import banks
    from ccas.parser.llm_reference import build_bill_llm_reference

    banks.ensure_discovered()
    settings = get_settings()
    return ParserIntake(
        staging_root=settings.staging_dir,
        master_key_manager=settings.master_key_manager,
        timeout=settings.pdf_parse_timeout_seconds,
        llm_reference=build_bill_llm_reference(),
        llm_enabled=settings.bill_parse_llm_reference_enabled,
    )


async def run_parse_job(
    session: AsyncSession,
    options: PipelineOptions | None = None,
    reporter: ProgressReporter | None = None,
) -> ParseSummary:
    """執行單次批次 PDF 解析。

    Args:
        session: 非同步 DB Session（由呼叫端注入）。
        options: Pipeline 執行參數（可選）。

    Returns:
        ParseSummary 統計摘要。
    """
    return await build_parser_intake().run(session, options=options, reporter=reporter)
