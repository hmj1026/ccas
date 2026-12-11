"""批次 PDF 解析核心邏輯（ParserIntake）。

從 ``ccas.parser.job`` 抽出可測試核心：以 Protocol ports 取代直接呼叫
``ccas.parser.staging`` 模組層函式與全域 ``registry``，讓單元測試得以注入
fake ports、無需真實 DB 即可覆蓋批次流程的各分支。``job.py`` 僅保留薄殼
委派給 :func:`build_parser_intake` 建立的 production 實例。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.ingestor.staging import resolve_staged_path
from ccas.parser import staging
from ccas.parser.base import BankParser, InMemoryPdf, ParseError, PdfInput
from ccas.parser.ocr import extract_text_from_pdf
from ccas.parser.pages import open_statement_pages
from ccas.parser.registry import ParserNotFoundError, registry
from ccas.parser.result import (
    ParseResult,
    StatementWriteOutcome,
    apply_quality_findings,
    finalize_parse_result,
    is_parse_result_acceptable,
)
from ccas.shared.attachment_persistence import persist_attachment_batch
from ccas.shared.pipeline_types import PipelineOptions
from ccas.shared.progress import NoopProgressReporter, ProgressReporter
from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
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


@dataclass(frozen=True)
class OcrFallbackResult:
    """文字層 OCR fallback 的候選與原始文字。"""

    result: ParseResult | None
    text: str = ""
    error: str = ""


class OcrFallbackPort(Protocol):
    """OCR fallback adapter。"""

    async def parse(
        self, pdf_path: PdfInput, candidates: Sequence[BankParser]
    ) -> OcrFallbackResult: ...


class LlmReferencePort(Protocol):
    """Optional LLM reference adapter。"""

    async def parse(
        self,
        *,
        bank_code: str,
        source_text: str,
        candidate: ParseResult | None,
    ) -> ParseResult | None: ...


@dataclass
class _DefaultOcrFallback:
    """Production OCR adapter with optional parser text adapters."""

    async def parse(
        self, pdf_path: PdfInput, candidates: Sequence[BankParser]
    ) -> OcrFallbackResult:
        text = await asyncio.to_thread(extract_text_from_pdf, pdf_path)
        if not text:
            return OcrFallbackResult(None, error="OCR 未產出文字")

        for parser in candidates:
            parse_text = getattr(parser, "parse_text", None)
            if not callable(parse_text):
                continue
            try:
                result = await asyncio.to_thread(parse_text, text)
            except Exception as exc:  # noqa: BLE001 -- try the next adapter
                logger.warning(
                    "OCR 文字解析失敗: parser=%s/%s error_type=%s",
                    parser.bank_code,
                    parser.version,
                    type(exc).__name__,
                )
                continue
            if isinstance(result, ParseResult):
                return OcrFallbackResult(
                    finalize_parse_result(result, method="ocr"), text=text
                )

        from ccas.parser.ocr import parse_ocr_text

        generic_result = (
            parse_ocr_text(text, candidates[0].bank_code) if candidates else None
        )
        if generic_result is not None:
            return OcrFallbackResult(generic_result, text=text)

        return OcrFallbackResult(None, text=text, error="OCR 文字無法形成帳單候選")


def _with_method(result: ParseResult, method: str) -> ParseResult:
    """Keep an injected candidate's metadata while setting its route method."""
    if result.parse_method == method:
        return result
    return replace(result, parse_method=method)  # type: ignore[arg-type]


def _apply_bank_quality_checks(
    parser: BankParser | None, result: ParseResult
) -> ParseResult:
    """Apply the selected parser's bank-specific checks when one is available."""
    if parser is None:
        return result
    return apply_quality_findings(result, parser.quality_checks(result))


def _try_parse(
    candidates: Sequence[BankParser], pdf_path: Path, pdf_bytes: bytes | None = None
) -> tuple[bool, ParseResult | None, str]:
    """依序嘗試候選 parser，回傳第一個成功的結果。

    Args:
        candidates: 排序後的候選 parser 列表。
        pdf_path: staged PDF 路徑，供診斷與保留來源名稱。
        pdf_bytes: 已在記憶體內解密的 PDF bytes。

    Returns:
        (success, result, error_message) 三元組。
    """

    errors: list[str] = []
    pdf_filename = pdf_path.name

    def parser_input() -> PdfInput:
        return pdf_path if pdf_bytes is None else InMemoryPdf(pdf_bytes, pdf_filename)

    pdf_input = parser_input()
    stack = ExitStack()
    try:
        pages = stack.enter_context(open_statement_pages(pdf_input))
    except Exception as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        for parser in candidates:
            logger.debug(
                "嘗試 parser %s/%s: %s",
                parser.bank_code,
                parser.version,
                pdf_filename,
            )
            logger.debug("無法開啟 PDF: %s", pdf_input, exc_info=exc_info)
            logger.debug(
                "parser %s/%s can_parse=False: %s",
                parser.bank_code,
                parser.version,
                pdf_filename,
            )
            errors.append(f"{parser.bank_code}/{parser.version}: can_parse=False")
    else:
        matched_result: ParseResult | None = None
        try:
            for parser in candidates:
                try:
                    logger.debug(
                        "嘗試 parser %s/%s: %s",
                        parser.bank_code,
                        parser.version,
                        pdf_filename,
                    )
                    if not parser.can_parse(pages):
                        logger.debug(
                            "parser %s/%s can_parse=False: %s",
                            parser.bank_code,
                            parser.version,
                            pdf_filename,
                        )
                        errors.append(
                            f"{parser.bank_code}/{parser.version}: can_parse=False"
                        )
                        continue
                    parsed_result = parser.parse(pages)
                    checked_result = _apply_bank_quality_checks(parser, parsed_result)
                    matched_result = finalize_parse_result(
                        checked_result, method="rules"
                    )
                    logger.info(
                        "parser 匹配成功: parser=%s/%s, bank_code=%s, pdf=%s",
                        parser.bank_code,
                        parser.version,
                        parser.bank_code,
                        pdf_filename,
                    )
                    break
                except ParseError as exc:
                    logger.error(
                        "parse 失敗: parser=%s/%s, pdf=%s, error_type=ParseError, "
                        "detail=%s",
                        parser.bank_code,
                        parser.version,
                        pdf_filename,
                        str(exc),
                        extra={
                            "pdf_filename": pdf_filename,
                            "bank_code": parser.bank_code,
                            "error_type": "ParseError",
                            "error_detail": str(exc),
                        },
                    )
                    errors.append(f"{parser.bank_code}/{parser.version}: {exc}")
                except Exception as exc:
                    logger.error(
                        "parse 非預期錯誤: parser=%s/%s, pdf=%s, error_type=%s, "
                        "detail=%s",
                        parser.bank_code,
                        parser.version,
                        pdf_filename,
                        type(exc).__name__,
                        str(exc),
                        exc_info=True,
                        extra={
                            "pdf_filename": pdf_filename,
                            "bank_code": parser.bank_code,
                            "error_type": type(exc).__name__,
                            "error_detail": str(exc),
                        },
                    )
                    errors.append(
                        f"{parser.bank_code}/{parser.version}: 非預期錯誤 {exc}"
                    )
        finally:
            try:
                stack.close()
            except Exception:
                # A close failure must not replace the candidate result already read.
                logger.debug("無法關閉 PDF 頁面: pdf=%s", pdf_filename, exc_info=True)

        if matched_result is not None:
            return True, matched_result, ""

    logger.warning(
        "所有 parser 均無法匹配: pdf=%s, 嘗試過=%s",
        pdf_filename,
        ", ".join(f"{p.bank_code}/{p.version}" for p in candidates),
        extra={
            "pdf_filename": pdf_filename,
            "attempted_parsers": [f"{p.bank_code}/{p.version}" for p in candidates],
        },
    )
    return False, None, "; ".join(errors)


class RegistryPort(Protocol):
    """Parser registry 的抽象介面（同步）。"""

    def resolve(
        self, bank_code: str, active_version: str | None = None
    ) -> list[BankParser]: ...


class BankConfigPort(Protocol):
    """銀行設定查詢的抽象介面。"""

    async def get_active_version(
        self, session: AsyncSession, bank_code: str
    ) -> str | None: ...


class ParsePersistencePort(Protocol):
    """Parse 流程的資料存取抽象介面。"""

    async def fetch_parseable(
        self, session: AsyncSession, options: PipelineOptions | None = None
    ) -> Sequence[StagedAttachment]: ...

    async def write_statement(
        self,
        session: AsyncSession,
        attachment: StagedAttachment,
        result: ParseResult,
        *,
        file_path: str | None,
        force: bool,
    ) -> StatementWriteOutcome:
        """寫入解析完成的帳單（查重、略過或強制重建）並將附件標為已解析。"""
        ...

    async def set_status(
        self,
        session: AsyncSession,
        attachment: StagedAttachment,
        *,
        status: StagedAttachmentStatus,
        error_reason: str | None = None,
    ) -> None: ...


@dataclass
class ParserIntake:
    """批次解析核心：以注入的 ports 取代模組層直接呼叫。"""

    registry: RegistryPort
    config: BankConfigPort
    persistence: ParsePersistencePort
    timeout_provider: Callable[[], float]
    staging_root_provider: Callable[[], str]
    master_key_manager_provider: Callable[[], MasterKeyManager] = lambda: (
        get_settings().master_key_manager
    )
    statement_pdf_reader: Callable[[Path, MasterKeyManager], bytes] = read_statement_pdf
    ocr_fallback: OcrFallbackPort | None = None
    llm_reference: LlmReferencePort | None = None
    llm_enabled_provider: Callable[[], bool] = lambda: False

    def __post_init__(self) -> None:
        if self.ocr_fallback is None:
            self.ocr_fallback = _DefaultOcrFallback()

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

        if raw_path is None:
            error_msg = f"缺少 staged_path，無法解析：bank_code={bank_code}"
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(error_msg)
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return

        try:
            staged_path = resolve_staged_path(self.staging_root_provider(), raw_path)
        except ValueError:
            error_msg = (
                f"staged_path 逃逸 staging 根目錄："
                f"bank_code={bank_code}, path={raw_path}"
            )
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(error_msg)
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return

        # 從 registry 取得候選 parser
        try:
            candidates = self.registry.resolve(bank_code, active_version)
        except ParserNotFoundError:
            error_msg = f"找不到 parser：bank_code={bank_code}"
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(error_msg)
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return

        # 在 thread 中執行同步 parse 邏輯，並以逾時隔離毒藥 PDF（單筆無限阻塞時，
        # event loop 不會被卡住）。注意：wait_for 逾時後背景 thread 仍會跑到
        # pdfplumber 自然返回（Python thread 無法強制中止），thread 會短暫洩漏，
        # 但 worker 可立即繼續處理下一筆——已達隔離目的。
        try:
            pdf_bytes = await asyncio.to_thread(
                self.statement_pdf_reader,
                staged_path,
                self.master_key_manager_provider(),
            )
        except MasterKeyMismatchError as exc:
            error_msg = str(exc)
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(
                "staged PDF master.key 不匹配: bank_code=%s pdf=%s",
                bank_code,
                attachment.original_filename,
                exc_info=True,
            )
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return
        except Exception as exc:  # noqa: BLE001 -- staged read failure is per item
            error_msg = (
                f"讀取 staged PDF 失敗：bank_code={bank_code}, path={raw_path}: {exc}"
            )
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(error_msg, exc_info=True)
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return

        try:
            success, parse_result, error_detail = await asyncio.wait_for(
                asyncio.to_thread(_try_parse, candidates, staged_path, pdf_bytes),
                timeout=self.timeout_provider(),
            )
        except TimeoutError:
            pdf_filename = attachment.original_filename or "unknown"
            error_msg = (
                f"PDF 解析逾時 (>{self.timeout_provider():.0f}s)，"
                f"疑似毒藥 PDF: {bank_code}/{pdf_filename}"
            )
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(
                error_msg,
                extra={
                    "pdf_filename": pdf_filename,
                    "bank_code": bank_code,
                    "error_type": "ParseTimeout",
                },
            )
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_msg,
            )
            return

        pdf_filename = attachment.original_filename or "unknown"

        # Zero-balance historical bills (e.g. SINOPAC 2021 無消費帳單) raise a
        # ParseError tagged with "zero-balance" — preserve the existing skip
        # semantics and do not send a non-bill to OCR/LLM.
        if not success and "zero-balance" in (error_detail or ""):
            summary.skipped_count += 1
            logger.info(
                "略過零額歷史帳單: bank_code=%s pdf=%s detail=%s",
                bank_code,
                pdf_filename,
                error_detail,
            )
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_SKIPPED,
                error_reason=error_detail,
            )
            return

        # Rules results must pass the statement-balance and other quality checks
        # before persistence; candidates that fail the gate continue through OCR.
        selected_result = (
            parse_result
            if success
            and parse_result is not None
            and is_parse_result_acceptable(parse_result)
            else None
        )
        if success and parse_result is not None and selected_result is None:
            logger.warning(
                "規則解析未通過品質檢查，進入 OCR fallback: "
                "bank_code=%s pdf=%s confidence=%.2f",
                bank_code,
                pdf_filename,
                parse_result.parse_confidence,
            )

        ocr_result = OcrFallbackResult(None, error="OCR 未執行")
        if selected_result is None:
            try:
                assert self.ocr_fallback is not None
                ocr_result = await self.ocr_fallback.parse(
                    InMemoryPdf(pdf_bytes, staged_path.name), candidates
                )
            except Exception as exc:  # noqa: BLE001 -- one attachment must continue
                ocr_result = OcrFallbackResult(None, error=f"OCR fallback 失敗: {exc}")
                logger.warning(
                    "OCR fallback 發生例外: bank_code=%s pdf=%s error_type=%s",
                    bank_code,
                    pdf_filename,
                    type(exc).__name__,
                    exc_info=True,
                )

            if ocr_result.result is not None:
                ocr_candidate = _with_method(ocr_result.result, "ocr")
                active_parser = candidates[0] if candidates else None
                ocr_candidate = _apply_bank_quality_checks(active_parser, ocr_candidate)
                if is_parse_result_acceptable(ocr_candidate):
                    selected_result = ocr_candidate
                else:
                    logger.warning(
                        "OCR 解析信心不足: bank_code=%s pdf=%s confidence=%.2f",
                        bank_code,
                        pdf_filename,
                        ocr_candidate.parse_confidence,
                    )

        if selected_result is None and self.llm_enabled_provider():
            if self.llm_reference is None:
                logger.error(
                    "LLM reference 已啟用但 adapter 不存在: bank_code=%s pdf=%s",
                    bank_code,
                    pdf_filename,
                )
            else:
                try:
                    llm_candidate = await self.llm_reference.parse(
                        bank_code=bank_code,
                        source_text=ocr_result.text,
                        candidate=ocr_result.result or parse_result,
                    )
                except Exception as exc:  # noqa: BLE001 -- fallback is optional
                    llm_candidate = None
                    logger.warning(
                        "LLM reference 失敗: bank_code=%s pdf=%s error_type=%s",
                        bank_code,
                        pdf_filename,
                        type(exc).__name__,
                        exc_info=True,
                    )
                if llm_candidate is not None:
                    llm_candidate = _with_method(llm_candidate, "llm")
                    active_parser = candidates[0] if candidates else None
                    llm_candidate = _apply_bank_quality_checks(
                        active_parser, llm_candidate
                    )
                    if is_parse_result_acceptable(llm_candidate):
                        selected_result = llm_candidate
                    else:
                        logger.warning(
                            "LLM reference 候選未通過 gate: "
                            "bank_code=%s pdf=%s confidence=%.2f",
                            bank_code,
                            pdf_filename,
                            llm_candidate.parse_confidence,
                        )

        if selected_result is None:
            error_detail = "; ".join(
                detail
                for detail in (
                    error_detail,
                    ocr_result.error,
                    "LLM reference 未啟用"
                    if not self.llm_enabled_provider()
                    else "所有候選未通過解析 gate",
                )
                if detail
            )
            error_msg = (
                f"所有 parser 皆失敗，所有解析路徑皆失敗 "
                f"({bank_code}/{pdf_filename}): {error_detail}"
            )
            summary.failed_count += 1
            summary.errors.append(error_msg)
            logger.error(
                error_msg,
                extra={
                    "pdf_filename": pdf_filename,
                    "bank_code": bank_code,
                    "error_type": "AllParsersFailed",
                    "error_detail": error_detail,
                },
            )
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=error_detail,
            )
            return

        parse_result = selected_result

        outcome = await self.persistence.write_statement(
            session,
            attachment,
            parse_result,
            file_path=str(staged_path),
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
            attachment.original_filename,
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

        attachments = await self.persistence.fetch_parseable(session, options)
        await reporter.stage_started("parse", total=len(attachments))
        if not attachments:
            logger.info("沒有待解析的附件，跳過 parsing")
            return summary

        # Stage N+1 cache: load each distinct bank_code's active_parser_version
        # ONCE instead of querying bank_configs per attachment.
        active_version_cache: dict[str, str | None] = {}
        for bank_code in {a.bank_code for a in attachments}:
            active_version_cache[bank_code] = await self.config.get_active_version(
                session, bank_code
            )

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
            await self.persistence.set_status(
                session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason=message,
            )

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


class _DbBankConfigPort:
    """Production ``BankConfigPort``：以 ``ccas.parser.staging`` 查詢 DB。"""

    async def get_active_version(
        self, session: AsyncSession, bank_code: str
    ) -> str | None:
        bank_config = await staging.get_bank_config(session, bank_code)
        return bank_config.active_parser_version if bank_config else None


class _DbParsePersistencePort:
    """Production ``ParsePersistencePort``：委派至 ``ccas.parser.staging``。"""

    async def fetch_parseable(
        self, session: AsyncSession, options: PipelineOptions | None = None
    ) -> Sequence[StagedAttachment]:
        return await staging.fetch_parseable_attachments(session, options)

    async def write_statement(
        self,
        session: AsyncSession,
        attachment: StagedAttachment,
        result: ParseResult,
        *,
        file_path: str | None,
        force: bool,
    ) -> StatementWriteOutcome:
        return await staging.write_parsed_statement(
            session, attachment, result, file_path=file_path, force=force
        )

    async def set_status(
        self,
        session: AsyncSession,
        attachment: StagedAttachment,
        *,
        status: StagedAttachmentStatus,
        error_reason: str | None = None,
    ) -> None:
        await staging.update_attachment_status(
            session, attachment, status=status, error_reason=error_reason
        )


def build_parser_intake() -> ParserIntake:
    """建立 production ``ParserIntake``（真實 DB ports、真實 registry）。"""
    from ccas.parser import banks
    from ccas.parser.llm_reference import build_bill_llm_reference

    banks.ensure_discovered()
    return ParserIntake(
        registry=registry,
        config=_DbBankConfigPort(),
        persistence=_DbParsePersistencePort(),
        timeout_provider=lambda: get_settings().pdf_parse_timeout_seconds,
        staging_root_provider=lambda: get_settings().staging_dir,
        llm_reference=build_bill_llm_reference(),
        llm_enabled_provider=lambda: get_settings().bill_parse_llm_reference_enabled,
    )
