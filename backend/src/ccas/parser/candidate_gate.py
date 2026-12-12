from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from typing import Protocol

from ccas.parser.base import BankParser, ParseError, PdfInput
from ccas.parser.llm_reference import LlmResponse
from ccas.parser.pages import StatementPages
from ccas.parser.result import (
    PARSE_CONFIDENCE_THRESHOLD,
    ParseMethod,
    ParseResult,
    QualityFinding,
    apply_quality_findings,
    finalize_parse_result,
    is_parse_result_acceptable,
    quality_findings_for_unmatched_rows,
)
from ccas.parser.zero_balance import ZeroBalanceStatement

logger = logging.getLogger(__name__)

BankChecks = Callable[[ParseResult], Sequence[QualityFinding]]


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
    ) -> LlmResponse | ParseResult | None: ...


@dataclass(frozen=True)
class Accepted:
    candidate: ParseResult


@dataclass(frozen=True)
class Rejected:
    reason: str
    candidate: ParseResult | None = None


@dataclass(frozen=True)
class ZeroBalance:
    """規則解析判定為零結帳單；intake 略過且不進 OCR/LLM。"""

    reason: str


def evaluate_candidate(
    raw: ParseResult | LlmResponse,
    method: ParseMethod,
    checks: BankChecks | None = None,
    *,
    pdf_filename: str = "unknown",
) -> Accepted | Rejected:
    response = None
    if isinstance(raw, LlmResponse):
        response = raw
        raw = response.candidate
    candidate = replace(raw, parse_method=method)
    if checks is not None:
        candidate = apply_quality_findings(candidate, checks(candidate))
    candidate = apply_quality_findings(
        candidate,
        quality_findings_for_unmatched_rows(candidate),
    )
    result = finalize_parse_result(candidate, method=method)
    # Generic OCR extracts only a summary, without supporting transaction rows.
    if (
        method == "ocr"
        and not raw.transactions
        and raw.statement_balance is None
        and result.parse_confidence == 1.0
    ):
        result = replace(result, parse_confidence=0.95)
    model_rejected = method == "llm" and (
        raw.parse_confidence < PARSE_CONFIDENCE_THRESHOLD or raw.needs_review
    )
    if not is_parse_result_acceptable(result) or model_rejected:
        context: dict[str, object] = {
            "pdf": pdf_filename,
            "bank_code": result.bank_code,
            "reason_count": len(result.review_reasons),
        }
        if response is not None:
            context.update(
                event="bill_parse_llm_reference_gate_rejected"
                if model_rejected
                else "bill_parse_llm_reference_cross_check_rejected",
                bill_identifier=response.bill_identifier,
                audit_timestamp=response.audit_timestamp,
            )
            if model_rejected:
                context["reason_count"] = response.reason_count
        logger.warning(
            "候選未通過解析 gate: bank_code=%s pdf=%s method=%s "
            "confidence=%.2f reasons=%d",
            result.bank_code,
            pdf_filename,
            method,
            result.parse_confidence,
            context["reason_count"],
            extra=context,
        )
        return Rejected(
            "; ".join(result.review_reasons) or "候選未通過解析 gate", result
        )
    return Accepted(result)


@dataclass(frozen=True)
class RulesAttempt:
    can_parse: bool | Exception
    verdict: Accepted | Rejected | ZeroBalance


def evaluate_rules_candidate(
    parser: BankParser,
    pages: StatementPages | None,
    *,
    pdf_filename: str,
) -> RulesAttempt:
    can_parse: bool | None = None
    try:
        logger.debug(
            "嘗試 parser %s/%s: %s",
            parser.bank_code,
            parser.version,
            pdf_filename,
        )
        can_parse = pages is not None and parser.can_parse(pages)
        if pages is None or not can_parse:
            logger.debug(
                "parser %s/%s can_parse=False: %s",
                parser.bank_code,
                parser.version,
                pdf_filename,
            )
            return RulesAttempt(
                False, Rejected(f"{parser.bank_code}/{parser.version}: can_parse=False")
            )
        verdict = evaluate_candidate(
            parser.parse(pages),
            "rules",
            parser.quality_checks,
            pdf_filename=pdf_filename,
        )
        logger.info(
            "parser 匹配成功: parser=%s/%s, bank_code=%s, pdf=%s",
            parser.bank_code,
            parser.version,
            parser.bank_code,
            pdf_filename,
        )
        return RulesAttempt(True, verdict)
    except ZeroBalanceStatement as exc:
        logger.info(
            "零結帳單判定: parser=%s/%s, pdf=%s, detail=%s",
            parser.bank_code,
            parser.version,
            pdf_filename,
            str(exc),
        )
        detail = f"{parser.bank_code}/{parser.version}: {exc}"
        return RulesAttempt(
            can_parse if can_parse is not None else exc, ZeroBalance(detail)
        )
    except ParseError as exc:
        logger.error(
            "parse 失敗: parser=%s/%s, pdf=%s, error_type=ParseError, detail=%s",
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
        return RulesAttempt(
            can_parse if can_parse is not None else exc,
            Rejected(f"{parser.bank_code}/{parser.version}: {exc}"),
        )
    except Exception as exc:
        logger.error(
            "parse 非預期錯誤: parser=%s/%s, pdf=%s, error_type=%s, detail=%s",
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
        return RulesAttempt(
            can_parse if can_parse is not None else exc,
            Rejected(f"{parser.bank_code}/{parser.version}: 非預期錯誤 {exc}"),
        )


def parse_rules(
    candidates: Sequence[BankParser],
    pdf: PdfInput,
    *,
    open_pages: Callable[[PdfInput], AbstractContextManager[StatementPages]],
    pdf_filename: str | None = None,
) -> Accepted | Rejected | ZeroBalance:
    pdf_filename = pdf_filename or pdf.name
    stack = ExitStack()
    try:
        pages = stack.enter_context(open_pages(pdf))
    except Exception:
        for parser in candidates:
            logger.debug(
                "無法開啟 PDF: %s parser=%s/%s",
                pdf_filename,
                parser.bank_code,
                parser.version,
                exc_info=True,
            )
        return evaluate_rules(None, candidates, pdf_filename=pdf_filename)
    try:
        return evaluate_rules(pages, candidates, pdf_filename=pdf_filename)
    finally:
        try:
            stack.close()
        except Exception:
            # A close failure must not replace the candidate result already read.
            logger.debug("無法關閉 PDF 頁面: pdf=%s", pdf_filename, exc_info=True)


def evaluate_rules(
    pages: StatementPages | None,
    candidates: Sequence[BankParser],
    *,
    pdf_filename: str,
) -> Accepted | Rejected | ZeroBalance:
    errors: list[str] = []
    zero_balance_errors: list[str] = []
    for parser in candidates:
        attempt = evaluate_rules_candidate(parser, pages, pdf_filename=pdf_filename)
        verdict = attempt.verdict
        if isinstance(verdict, Accepted) or (
            isinstance(verdict, Rejected) and verdict.candidate is not None
        ):
            return verdict
        errors.append(verdict.reason)
        if isinstance(verdict, ZeroBalance):
            zero_balance_errors.append(verdict.reason)
    logger.warning(
        "所有 parser 均無法匹配: pdf=%s, 嘗試過=%s",
        pdf_filename,
        ", ".join(f"{p.bank_code}/{p.version}" for p in candidates),
        extra={
            "pdf_filename": pdf_filename,
            "attempted_parsers": [f"{p.bank_code}/{p.version}" for p in candidates],
        },
    )
    joined = "; ".join(errors)
    if errors and len(zero_balance_errors) == len(errors):
        return ZeroBalance(joined)
    return Rejected(joined)


async def select_candidate(
    rules: Accepted | Rejected | ZeroBalance,
    *,
    pdf: PdfInput,
    pdf_filename: str,
    bank_code: str,
    candidates: Sequence[BankParser],
    ocr: OcrFallbackPort,
    llm: LlmReferencePort | None,
    llm_enabled: Callable[[], bool],
) -> Accepted | Rejected | ZeroBalance:
    if isinstance(rules, (Accepted, ZeroBalance)):
        return rules

    checks = candidates[0].quality_checks if candidates else None
    try:
        fallback = await ocr.parse(pdf, candidates)
    except Exception as exc:
        logger.warning(
            "OCR fallback 發生例外: bank_code=%s pdf=%s error_type=%s",
            bank_code,
            pdf_filename,
            type(exc).__name__,
            exc_info=True,
            extra={
                "bank_code": bank_code,
                "pdf": pdf_filename,
                "error_type": type(exc).__name__,
            },
        )
        fallback = OcrFallbackResult(None, error=f"OCR fallback 失敗: {exc}")
    if fallback.result is not None:
        verdict = evaluate_candidate(
            fallback.result, "ocr", checks, pdf_filename=pdf_filename
        )
        if isinstance(verdict, Accepted):
            return verdict

    enabled = llm_enabled()
    if enabled and llm is None:
        logger.error(
            "LLM reference 已啟用但 adapter 不存在: bank_code=%s pdf=%s",
            bank_code,
            pdf_filename,
        )
    if enabled and llm is not None:
        try:
            response = await llm.parse(
                bank_code=bank_code,
                source_text=fallback.text,
                candidate=fallback.result or rules.candidate,
            )
        except Exception as exc:
            logger.warning(
                "LLM reference 失敗: bank_code=%s pdf=%s error_type=%s",
                bank_code,
                pdf_filename,
                type(exc).__name__,
                exc_info=True,
            )
            response = None
        if response is not None:
            verdict = evaluate_candidate(
                response,
                "llm",
                checks,
                pdf_filename=pdf_filename,
            )
            if isinstance(verdict, Accepted):
                return verdict

    details = (
        rules.reason if rules.candidate is None else "",
        fallback.error,
        "所有候選未通過解析 gate" if enabled else "LLM reference 未啟用",
    )
    return Rejected("; ".join(filter(None, details)))
