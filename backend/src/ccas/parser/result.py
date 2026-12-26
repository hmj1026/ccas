"""ParseResult 資料結構。

定義 parser 輸出的正規化帳單與交易明細格式，
不直接耦合 ORM model，由 orchestrator 負責持久化。
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Literal

from ccas.shared.payment_rows import TransactionKind, classify_transaction

ParseMethod = Literal["rules", "ocr", "llm"]
PARSE_CONFIDENCE_THRESHOLD = 0.85
_CONFIDENCE_QUANTUM = Decimal("0.01")
_BILLING_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_CARD_LAST4_RE = re.compile(r"^\d{4}$")
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True)
class TransactionItem:
    """單筆交易明細。

    Attributes:
        trans_date: 交易日期。
        merchant: 商家名稱。
        amount: 金額（整數，元為單位）。
        posting_date: 入帳日期（可為 None）。
        currency: 幣別，預設 "TWD"。
        original_amount: 外幣原始金額（可為 None）。
        card_last4: 卡號末四碼（可為 None）。
        installment_current: 目前期數（可為 None）。
        installment_total: 總期數（可為 None）。
    """

    trans_date: date
    merchant: str
    amount: int
    posting_date: date | None = None
    currency: str = "TWD"
    original_amount: int | None = None
    card_last4: str | None = None
    installment_current: int | None = None
    installment_total: int | None = None


@dataclass(frozen=True)
class StatementBalance:
    """帳單摘要勾稽所需的金額欄位。"""

    carried_balance: int
    new_charges: int | None
    other_charges: int = 0
    payments_received: int | None = None


@dataclass(frozen=True)
class ForeignCurrencyBalance:
    """非臺幣幣別的帳單摘要應繳餘額。"""

    currency: str
    total_amount: Decimal
    min_payment: Decimal | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.currency, str)
            or not _ISO_CURRENCY_RE.fullmatch(self.currency)
            or self.currency == "TWD"
        ):
            raise ValueError(f"Invalid foreign currency: {self.currency!r}")
        if (
            not isinstance(self.total_amount, Decimal)
            or not self.total_amount.is_finite()
        ):
            raise ValueError(f"Invalid foreign total_amount: {self.total_amount!r}")
        if self.min_payment is not None and (
            not isinstance(self.min_payment, Decimal)
            or not self.min_payment.is_finite()
        ):
            raise ValueError(f"Invalid foreign min_payment: {self.min_payment!r}")


@dataclass(frozen=True)
class QualityFinding:
    """One review reason and whether it blocks the candidate.

    A blocking finding questions the parsed fields and sends the statement to
    the next parser route; an advisory one only asks a person to look.
    """

    reason: str
    blocking: bool


@dataclass(frozen=True)
class ParseResult:
    """Parser 解析結果。

    承載正規化的帳單摘要與交易明細列表，
    不直接耦合 ORM model。

    Attributes:
        bank_code: 銀行代碼。
        billing_month: 帳單月份（格式如 "2026-03"）。
        total_amount: 應繳總額（整數，元為單位）。
        min_payment: 最低應繳金額（TWD 整數元）；未擷取時為 None，不參與解析品質檢查。
        closing_date: 結帳日；未擷取時為 None。
        due_date: 繳費截止日；僅在 ``no_payment_due`` 成立、應繳總額 <= 0 且至少
            有一筆交易明細時可為 ``None``（銀行註明無需繳款的信用卡帳單）。
        no_payment_due: 銀行在帳單上印出「無需繳款」通知，且 parser 因此接受
            沒有繳費截止日。是 ``due_date=None`` 的必要證據之一。
        transactions: 交易明細列表（tuple，不可變）。
        due_date_estimated: 內部觀測旗標。為 ``True`` 時表示 ``due_date``
            為估算值（非帳單明載），目前僅 CTBC 兩頁帳單在缺乏精確截止日時
            退而估算為當月 28 日的路徑會設為 ``True``。此旗標**不**對外暴露於
            任何 API/前端 schema，僅供持久化、可觀測性與提醒邏輯使用。
        parse_method: 產生此結果的路徑（rules、ocr 或 llm）。
        parse_confidence: 0.0～1.0 的可重現解析信心分數。
        needs_review: 是否需要人工審查。
        findings: 觸發人工審查的原因，各自標明是否阻擋採用。
            ``review_reasons`` 是其可讀文字，供持久化使用。
        statement_balance: 僅供解析品質檢查使用，不存入 Bill 或外部 schema。
    """

    bank_code: str
    billing_month: str
    total_amount: int
    due_date: date | None
    transactions: tuple[TransactionItem, ...]
    due_date_estimated: bool = False
    parse_method: ParseMethod = "rules"
    parse_confidence: float = 1.0
    needs_review: bool = False
    findings: tuple[QualityFinding, ...] = ()
    min_payment: int | None = None
    closing_date: date | None = None
    statement_balance: StatementBalance | None = None
    foreign_balances: tuple[ForeignCurrencyBalance, ...] = ()
    skipped_foreign_txn_count: int = 0
    unmatched_row_count: int | None = None
    no_payment_due: bool = False

    @property
    def review_reasons(self) -> tuple[str, ...]:
        """Readable text of every finding, in order, for persistence."""
        return tuple(finding.reason for finding in self.findings)


BankChecks = Callable[["ParseResult"], Sequence[QualityFinding]]


@dataclass(frozen=True)
class ParseAssessment:
    """The one quality verdict for a rules, OCR or LLM candidate.

    ``result`` is the candidate with its method, confidence and findings set;
    ``acceptable`` is whether the global gate adopts it.
    """

    result: ParseResult
    field_score: float
    check_score: float
    acceptable: bool
    model_rejected: bool = False


def _merge_findings(
    existing: Sequence[QualityFinding], new: Sequence[QualityFinding]
) -> tuple[QualityFinding, ...]:
    """Deduplicate by reason in first-seen order; blocking wins over advisory."""
    merged: dict[str, QualityFinding] = {}
    for finding in (*existing, *new):
        current = merged.get(finding.reason)
        if current is None or (finding.blocking and not current.blocking):
            merged[finding.reason] = finding
    return tuple(merged.values())


def _is_valid_billing_month(value: object) -> bool:
    if not isinstance(value, str):
        return False
    match = _BILLING_MONTH_RE.fullmatch(value)
    if match is None:
        return False
    return 1 <= int(match.group(2)) <= 12


def _has_no_payment_due_evidence(result: ParseResult, amount_valid: bool) -> bool:
    """A missing due date is valid only on the bank's notice that nothing is owed.

    All three must hold: the parser saw the 無需繳款 notice, the amount due is
    zero or less, and at least one transaction was parsed. Anything less is a
    due date that failed to extract.
    """
    return (
        result.no_payment_due is True
        and amount_valid
        and result.total_amount <= 0
        and bool(result.transactions)
    )


def _field_validity(result: ParseResult) -> tuple[bool, bool, bool, bool]:
    """Return validity for bank, month, amount and due date in that order."""
    amount_valid = isinstance(result.total_amount, int) and not isinstance(
        result.total_amount, bool
    )
    due_date_valid = (
        isinstance(result.due_date, date) and result.due_date > date.min
        if result.due_date is not None
        else _has_no_payment_due_evidence(result, amount_valid)
    )
    return (
        isinstance(result.bank_code, str) and bool(result.bank_code.strip()),
        _is_valid_billing_month(result.billing_month),
        amount_valid,
        due_date_valid,
    )


def _transaction_amount_totals(result: ParseResult) -> tuple[int, int]:
    payment_amount = sum(
        item.amount
        for item in result.transactions
        if classify_transaction(result.bank_code, item.merchant, item.amount)
        is TransactionKind.PAYMENT
    )
    non_payment_amount = sum(
        item.amount
        for item in result.transactions
        if classify_transaction(result.bank_code, item.merchant, item.amount)
        is not TransactionKind.PAYMENT
    )
    return payment_amount, non_payment_amount


def statement_balance_reconciliation_failures(
    result: ParseResult,
) -> tuple[str, ...] | None:
    """摘要勾稽失敗原因；若未讀到摘要列則回傳 ``None``。"""
    if result.statement_balance is None:
        return None
    balance = result.statement_balance
    payment_amount, non_payment_amount = _transaction_amount_totals(result)
    failures: list[str] = []
    if balance.new_charges is not None:
        summary_total = (
            balance.carried_balance + balance.new_charges + balance.other_charges
        )
        if summary_total != result.total_amount:
            failures.append(
                "摘要勾稽不符：摘要計算金額 "
                f"{summary_total:,} ≠ 本期應繳 {result.total_amount:,}"
            )
        if non_payment_amount != balance.new_charges:
            failures.append(
                "摘要勾稽不符：交易明細合計 "
                f"{non_payment_amount:,} ≠ 本期新增 {balance.new_charges:,}"
            )
    else:
        calculated_total = (
            balance.carried_balance + non_payment_amount + balance.other_charges
        )
        if calculated_total != result.total_amount:
            failures.append(
                "摘要勾稽不符：結轉餘額與交易明細合計 "
                f"{calculated_total:,} ≠ 本期應繳 {result.total_amount:,}"
            )
    if balance.payments_received is not None:
        received_from_rows = -payment_amount
        if received_from_rows != balance.payments_received:
            failures.append(
                "摘要勾稽不符：繳款列合計 "
                f"{received_from_rows:,} ≠ 摘要已繳金額 "
                f"{balance.payments_received:,}"
            )
    return tuple(failures)


def statement_balance_reconciliation_confirmed(result: ParseResult) -> bool:
    """是否已執行且通過摘要勾稽。"""
    failures = statement_balance_reconciliation_failures(result)
    return failures is not None and not failures


_UNMATCHED_ROW_ADVISORY = "有 {count} 筆日期開頭的明細列無法符合交易格式"


_SKIPPED_FOREIGN_TXN_ADVISORY = (
    "{bank_code} 帳單含 {count} 筆外幣交易明細，但未擷取到外幣應繳餘額"
)


def _skipped_foreign_findings(
    result: ParseResult,
) -> tuple[QualityFinding, ...]:
    count = result.skipped_foreign_txn_count
    if count <= 0 or result.foreign_balances:
        return ()
    return (
        QualityFinding(
            _SKIPPED_FOREIGN_TXN_ADVISORY.format(
                bank_code=result.bank_code,
                count=count,
            ),
            blocking=False,
        ),
    )


def _unmatched_row_findings(
    result: ParseResult,
) -> tuple[QualityFinding, ...]:
    """Advisory for unmatched rows only when summary reconciliation did not pass."""
    count = result.unmatched_row_count
    if count is None or count <= 0:
        return ()
    if statement_balance_reconciliation_confirmed(result):
        return ()
    return (
        QualityFinding(
            _UNMATCHED_ROW_ADVISORY.format(count=count),
            blocking=False,
        ),
    )


def _applicable_checks(
    result: ParseResult,
) -> tuple[int, int, tuple[QualityFinding, ...]]:
    """Return passed checks, total checks and human-readable failures."""
    passed = 0
    total = 0
    findings: list[QualityFinding] = []

    balance_failures = statement_balance_reconciliation_failures(result)
    if balance_failures is not None:
        total += 1
        if balance_failures:
            findings.extend(
                QualityFinding(reason, blocking=True) for reason in balance_failures
            )
        else:
            passed += 1
    elif result.parse_method == "rules":
        if result.transactions:
            findings.append(
                QualityFinding("讀不到帳單摘要，未執行摘要勾稽", blocking=False)
            )
        elif result.total_amount != 0:
            total += 1
            findings.append(
                QualityFinding("讀不到帳單摘要且沒有交易明細", blocking=True)
            )
    elif result.transactions:
        spending_amount = sum(
            item.amount
            for item in result.transactions
            if (
                classify_transaction(result.bank_code, item.merchant, item.amount)
                is TransactionKind.SPENDING
            )
        )
        total += 1
        if spending_amount == result.total_amount:
            passed += 1
        else:
            findings.append(
                QualityFinding("交易明細加總與帳單總額不一致", blocking=True)
            )

    due_date = result.due_date
    if result.transactions and due_date is not None:
        total += 1
        if all(item.trans_date <= due_date for item in result.transactions):
            passed += 1
        else:
            findings.append(QualityFinding("交易日期超過繳費截止日", blocking=True))

    if result.transactions:
        card_values = [
            item.card_last4 for item in result.transactions if item.card_last4
        ]
        if card_values:
            total += 1
            if all(_CARD_LAST4_RE.fullmatch(value) for value in card_values):
                passed += 1
            else:
                findings.append(QualityFinding("卡號末四碼格式不正確", blocking=True))

    return passed, total, tuple(findings)


_OCR_SUMMARY_ONLY_CONFIDENCE = Decimal("0.95")


def assess_parse_result(
    raw: ParseResult,
    *,
    method: ParseMethod,
    bank_checks: BankChecks | None = None,
) -> ParseAssessment:
    """Assess a parse candidate once, from raw parser output to gate verdict.

    Bank findings and row advisories precede required fields,
    cross checks, and the method rules (an OCR summary without rows caps at
    0.95; an LLM answer the model itself flagged is rejected). Confidence is
    ``round_half_up(0.7 * field_score + 0.3 * check_score, 2)``. The candidate
    is acceptable when confidence reaches the threshold, no finding blocks,
    and ``needs_review`` is backed by a finding.
    """
    candidate = replace(raw, parse_method=method)
    findings = list(bank_checks(candidate)) if bank_checks is not None else []
    findings.extend(_skipped_foreign_findings(candidate))
    findings.extend(_unmatched_row_findings(candidate))

    fields = _field_validity(candidate)
    field_score = Decimal(sum(fields)) / Decimal(4)
    passed_checks, total_checks, checks = _applicable_checks(candidate)
    check_score = (
        Decimal(passed_checks) / Decimal(total_checks) if total_checks else Decimal(1)
    )
    confidence = (Decimal("0.7") * field_score + Decimal("0.3") * check_score).quantize(
        _CONFIDENCE_QUANTUM, rounding=ROUND_HALF_UP
    )

    findings.extend(checks)
    field_names = ("bank_code", "billing_month", "total_amount", "due_date")
    findings.extend(
        QualityFinding(f"必要欄位 {name} 無效", blocking=True)
        for name, is_valid in zip(field_names, fields, strict=True)
        if not is_valid
    )
    if confidence < Decimal(str(PARSE_CONFIDENCE_THRESHOLD)):
        findings.append(
            QualityFinding(
                f"解析信心 {confidence:.2f} 低於門檻 {PARSE_CONFIDENCE_THRESHOLD:.2f}",
                blocking=True,
            )
        )
    # Generic OCR extracts only a summary, without supporting transaction rows.
    if (
        method == "ocr"
        and not raw.transactions
        and raw.statement_balance is None
        and confidence == 1
    ):
        confidence = _OCR_SUMMARY_ONLY_CONFIDENCE

    merged = _merge_findings(raw.findings, findings)
    result = replace(
        candidate,
        parse_confidence=float(confidence),
        needs_review=bool(merged) or raw.needs_review,
        findings=merged,
    )
    model_rejected = method == "llm" and (
        raw.parse_confidence < PARSE_CONFIDENCE_THRESHOLD or raw.needs_review
    )
    acceptable = (
        not model_rejected
        and PARSE_CONFIDENCE_THRESHOLD <= result.parse_confidence <= 1.0
        and (not result.needs_review or bool(result.findings))
        and not any(finding.blocking for finding in result.findings)
    )
    return ParseAssessment(
        result=result,
        field_score=float(field_score),
        check_score=float(check_score),
        acceptable=acceptable,
        model_rejected=model_rejected,
    )


class StatementWriteOutcome(StrEnum):
    """解析完成的帳單寫入結果。"""

    CREATED = "created"
    """沒有同銀行同帳單月份的既有帳單，已建立。"""
    REBUILT = "rebuilt"
    """force 模式下刪除既有帳單並重建。"""
    SKIPPED = "skipped"
    """已有同銀行同帳單月份的帳單，未寫入。"""
