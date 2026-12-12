from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from ccas.parser.base import BankParser, ParseError, PdfInput
from ccas.parser.pages import StatementPages
from ccas.parser.result import (
    PARSE_CONFIDENCE_THRESHOLD,
    ParseMethod,
    ParseResult,
    QualityFinding,
    apply_quality_findings,
    finalize_parse_result,
    is_parse_result_acceptable,
)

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
    ) -> ParseResult | None: ...


@dataclass(frozen=True)
class Accepted:
    candidate: ParseResult


@dataclass(frozen=True)
class Rejected:
    reason: str
    candidate: ParseResult | None = None


def evaluate_candidate(
    raw: ParseResult,
    method: ParseMethod,
    checks: BankChecks | None = None,
) -> Accepted | Rejected:
    candidate = replace(raw, parse_method=method)
    if checks is not None:
        candidate = apply_quality_findings(candidate, checks(candidate))
    result = finalize_parse_result(candidate, method=method)
    # Generic OCR extracts only a summary, without supporting transaction rows.
    if (
        method == "ocr"
        and not raw.transactions
        and raw.statement_balance is None
        and result.parse_confidence == 1.0
    ):
        result = replace(result, parse_confidence=0.95)
    if not is_parse_result_acceptable(result) or (
        method == "llm"
        and (raw.parse_confidence < PARSE_CONFIDENCE_THRESHOLD or raw.needs_review)
    ):
        logger.warning(
            "候選未通過解析 gate: bank_code=%s method=%s confidence=%.2f reasons=%d",
            result.bank_code,
            method,
            result.parse_confidence,
            len(result.review_reasons),
        )
        return Rejected(
            "; ".join(result.review_reasons) or "候選未通過解析 gate", result
        )
    return Accepted(result)


def rules_failure(
    candidates: Sequence[BankParser], pdf_filename: str, errors: Sequence[str]
) -> Rejected:
    logger.warning(
        "所有 parser 均無法匹配: pdf=%s, 嘗試過=%s",
        pdf_filename,
        ", ".join(f"{p.bank_code}/{p.version}" for p in candidates),
        extra={
            "pdf_filename": pdf_filename,
            "attempted_parsers": [f"{p.bank_code}/{p.version}" for p in candidates],
        },
    )
    return Rejected("; ".join(errors))


def evaluate_rules(
    pages: StatementPages,
    candidates: Sequence[BankParser],
    checks_for: Callable[[BankParser], BankChecks],
) -> Accepted | Rejected:
    errors: list[str] = []
    pdf_filename = pages.source_name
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
                errors.append(f"{parser.bank_code}/{parser.version}: can_parse=False")
                continue
            verdict = evaluate_candidate(
                parser.parse(pages), "rules", checks_for(parser)
            )
            logger.info(
                "parser 匹配成功: parser=%s/%s, bank_code=%s, pdf=%s",
                parser.bank_code,
                parser.version,
                parser.bank_code,
                pdf_filename,
            )
            return verdict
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
            errors.append(f"{parser.bank_code}/{parser.version}: {exc}")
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
            errors.append(f"{parser.bank_code}/{parser.version}: 非預期錯誤 {exc}")
    return rules_failure(candidates, pdf_filename, errors)


async def select_candidate(
    rules: Accepted | Rejected,
    *,
    pdf: PdfInput,
    bank_code: str,
    candidates: Sequence[BankParser],
    ocr: OcrFallbackPort,
    checks: BankChecks | None,
    llm: LlmReferencePort | None,
    llm_enabled: Callable[[], bool],
) -> Accepted | Rejected:
    if isinstance(rules, Accepted):
        return rules

    try:
        fallback = await ocr.parse(pdf, candidates)
        if fallback.result is not None:
            verdict = evaluate_candidate(fallback.result, "ocr", checks)
            if isinstance(verdict, Accepted):
                return verdict
    except Exception as exc:
        logger.warning("OCR fallback 發生例外: bank_code=%s", bank_code, exc_info=True)
        fallback = OcrFallbackResult(None, error=f"OCR fallback 失敗: {exc}")

    enabled = llm_enabled()
    if enabled and llm is None:
        logger.error("LLM reference 已啟用但 adapter 不存在: bank_code=%s", bank_code)
    if enabled and llm is not None:
        try:
            raw = await llm.parse(
                bank_code=bank_code,
                source_text=fallback.text,
                candidate=fallback.result or rules.candidate,
            )
            if raw is not None:
                verdict = evaluate_candidate(raw, "llm", checks)
                if isinstance(verdict, Accepted):
                    return verdict
        except Exception:
            logger.warning("LLM reference 失敗: bank_code=%s", bank_code, exc_info=True)

    details = (
        rules.reason if rules.candidate is None else "",
        fallback.error,
        "所有候選未通過解析 gate" if enabled else "LLM reference 未啟用",
    )
    return Rejected("; ".join(filter(None, details)))
