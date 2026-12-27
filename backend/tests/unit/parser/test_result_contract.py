"""Tests for the parser result contract and generated schema."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.bill_summary import StatementBalance
from ccas.parser.candidate_gate import Accepted, Rejected, evaluate_candidate
from ccas.parser.result import (
    PARSE_CONFIDENCE_THRESHOLD,
    ForeignCurrencyBalance,
    ParseMethod,
    ParseResult,
    QualityFinding,
    TransactionItem,
    assess_parse_result,
)
from ccas.parser.result_schema import BillParseResultSchema


def _result(**overrides: object) -> ParseResult:
    values: dict[str, object] = {
        "bank_code": "CTBC",
        "billing_month": "2026-03",
        "total_amount": 100,
        "due_date": date(2026, 4, 15),
        "transactions": (
            TransactionItem(
                trans_date=date(2026, 3, 10),
                merchant="全聯",
                amount=100,
                card_last4="1234",
            ),
        ),
    }
    values.update(overrides)
    return ParseResult(**values)  # type: ignore[arg-type]


def _balance(**overrides: int | None) -> StatementBalance:
    values: dict[str, int | None] = {
        "carried_balance": 0,
        "new_charges": 100,
        "other_charges": 0,
        "payments_received": None,
    }
    values.update(overrides)
    return StatementBalance(**values)  # type: ignore[arg-type]


def test_valid_defaults_and_full_confidence_assessments() -> None:
    default = _result()
    assert default.parse_method == "rules"
    assert default.parse_confidence == 1.0
    assert default.needs_review is False
    assert default.review_reasons == ()

    # Missing optional summary metadata does not affect assessment.
    with_balance = _result(statement_balance=StatementBalance(0, 100))
    assert with_balance.min_payment is None
    assert with_balance.closing_date is None
    rules_assessed = assess_parse_result(with_balance, method=with_balance.parse_method)
    assert rules_assessed.result.needs_review is False
    assert rules_assessed.result.parse_confidence == 1.0

    # Full valid OCR result is acceptable with confidence 1.0.
    ocr_assessed = assess_parse_result(_result(), method="ocr")
    assert ocr_assessed.result.parse_method == "ocr"
    assert ocr_assessed.result.parse_confidence == 1.0
    assert ocr_assessed.result.needs_review is False
    assert ocr_assessed.result.review_reasons == ()
    assert ocr_assessed.acceptable


def test_invalid_required_fields_and_confidence_rounding() -> None:
    # Three of four fields rounds half-up to 0.83.
    missing_bank = assess_parse_result(_result(bank_code=""), method="rules")
    assert missing_bank.field_score == 0.75
    assert missing_bank.check_score == 1.0
    assert missing_bank.result.parse_confidence == 0.83
    assert missing_bank.result.needs_review is True
    assert "bank_code" in " ".join(missing_bank.result.review_reasons)
    assert PARSE_CONFIDENCE_THRESHOLD == 0.85

    # Bool total_amount is rejected as invalid.
    bool_total = assess_parse_result(_result(total_amount=True), method="rules")
    assert bool_total.field_score == 0.75
    assert bool_total.result.needs_review is True
    assert any("total_amount" in reason for reason in bool_total.result.review_reasons)

    # date.min (e.g. "0001-01-01" from LLM JSON) is not a valid due date.
    min_due = assess_parse_result(_result(due_date=date.min), method="rules")
    assert "必要欄位 due_date 無效" in min_due.result.review_reasons
    assert min_due.acceptable is False


def test_ocr_and_llm_detail_sum_check_without_summary() -> None:
    methods: tuple[ParseMethod, ...] = ("ocr", "llm")
    for method in methods:
        assessed = assess_parse_result(
            _result(total_amount=101, parse_method=method), method=method
        )
        assert assessed.result.parse_confidence == 0.9, method
        assert assessed.result.needs_review is True, method
        assert "交易明細加總與帳單總額不一致" in assessed.result.review_reasons, method
        assert any("總額" in r for r in assessed.result.review_reasons), method
        assert assessed.acceptable is False, method


def test_rules_without_summary_findings_by_rows_and_total() -> None:
    # With rows -> non-blocking advisory, acceptable stays True.
    with_rows_assessed = assess_parse_result(
        _result(total_amount=101, statement_balance=None), method="rules"
    )
    with_rows = with_rows_assessed.result
    assert with_rows.parse_confidence == 1.0
    assert with_rows.needs_review is True
    assert with_rows.review_reasons == ("讀不到帳單摘要，未執行摘要勾稽",)
    assert with_rows.findings[0].blocking is False
    assert with_rows_assessed.acceptable is True

    # Empty + nonzero total (positive or negative) -> blocking failure.
    for label, total_amount in [("positive", 100), ("negative", -500)]:
        assessed = assess_parse_result(
            _result(total_amount=total_amount, transactions=(), statement_balance=None),
            method="rules",
        )
        assert assessed.result.needs_review is True, label
        assert "讀不到帳單摘要且沒有交易明細" in assessed.result.review_reasons, label
        assert assessed.acceptable is False, label

    # Empty + zero total -> clean.
    empty_zero = assess_parse_result(
        _result(total_amount=0, transactions=(), statement_balance=None), method="rules"
    ).result
    assert empty_zero.needs_review is False
    assert empty_zero.review_reasons == ()


def test_payment_row_handling_in_ocr_sum_check() -> None:
    payment = TransactionItem(date(2026, 3, 8), "本行自動扣繳", -30)
    groceries = TransactionItem(date(2026, 3, 9), "全聯", 100)
    cvs = TransactionItem(date(2026, 3, 10), "便利商店", 50)
    refund = TransactionItem(date(2026, 3, 11), "退款商店", -20)

    # CATHAY excludes payment row when remaining transactions match total.
    matched = assess_parse_result(
        _result(
            bank_code="CATHAY",
            total_amount=130,
            transactions=(payment, groceries, cvs, refund),
        ),
        method="ocr",
    ).result
    assert matched.needs_review is False
    assert matched.review_reasons == ()

    # Payment row does not hide mismatch in remaining transactions.
    mismatched = assess_parse_result(
        _result(
            bank_code="CATHAY",
            total_amount=131,
            transactions=(payment, groceries, cvs, refund),
        ),
        method="ocr",
    ).result
    assert mismatched.needs_review is True
    assert "交易明細加總與帳單總額不一致" in mismatched.review_reasons

    # Same payment text under another bank still counts in sum check.
    other_bank = assess_parse_result(
        _result(bank_code="CTBC", total_amount=100, transactions=(payment, groceries)),
        method="ocr",
    ).result
    assert other_bank.needs_review is True
    assert "交易明細加總與帳單總額不一致" in other_bank.review_reasons

    # Only payment row with zero total passes sum check.
    only_payment = assess_parse_result(
        _result(bank_code="CATHAY", total_amount=0, transactions=(payment,)),
        method="ocr",
    ).result
    assert only_payment.needs_review is False
    assert only_payment.review_reasons == ()


def test_cathay_quality_checks_empty_and_populated_cases() -> None:
    parser = CathayV1Parser()

    nonzero_empty = _result(bank_code="CATHAY", transactions=())
    findings = parser.quality_checks(nonzero_empty)
    assert findings == (
        QualityFinding("CATHAY 帳單總額非零但未擷取到交易明細", blocking=True),
    )
    assessed = assess_parse_result(
        nonzero_empty, method="rules", bank_checks=parser.quality_checks
    )
    assert assessed.result.needs_review is True
    assert assessed.result.findings[0] == findings[0]
    assert assessed.acceptable is False

    zero_empty = assess_parse_result(
        _result(bank_code="CATHAY", total_amount=0, transactions=()),
        method="rules",
        bank_checks=parser.quality_checks,
    ).result
    assert zero_empty.needs_review is False
    assert zero_empty.review_reasons == ()

    assert parser.quality_checks(_result(bank_code="CATHAY")) == ()


def test_bank_findings_ordering_and_non_blocking_preservation() -> None:
    reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
    balanced = _result(statement_balance=StatementBalance(0, 100))

    # Non-blocking finding survives finalization and remains acceptable.
    finalized = assess_parse_result(
        balanced,
        method="rules",
        bank_checks=lambda _: (QualityFinding(reason, blocking=False),),
    )
    assert finalized.result.parse_confidence == 1.0
    assert finalized.result.needs_review is True
    assert finalized.result.review_reasons == (reason,)
    assert finalized.acceptable is True

    # Non-blocking finding does not override an assessment failure.
    with_failure = assess_parse_result(
        _result(total_amount=101),
        method="ocr",
        bank_checks=lambda _: (QualityFinding(reason, blocking=False),),
    )
    assert with_failure.result.needs_review is True
    assert len(with_failure.result.review_reasons) == 2
    assert with_failure.acceptable is False

    # Bank findings precede confidence findings across all parse methods.
    finding = QualityFinding("銀行檢查", blocking=False)
    methods: tuple[ParseMethod, ...] = ("rules", "ocr", "llm")
    for method in methods:
        accepted = evaluate_candidate(balanced, method, lambda _: (finding,))
        assert isinstance(accepted, Accepted), method
        assert accepted.candidate.parse_confidence == 1.0, method

        rejected = evaluate_candidate(
            _result(billing_month="2026-13"), method, lambda _: (finding,)
        )
        assert isinstance(rejected, Rejected), method
        assert rejected.candidate is not None, method
        assert rejected.candidate.review_reasons[0] == finding.reason, method


def test_blocking_finding_precedence_cannot_be_downgraded_by_text() -> None:
    # Blocking finding survives an identical advisory message across methods.
    balanced = _result(statement_balance=StatementBalance(0, 100))
    findings = (
        QualityFinding("同文", blocking=True),
        QualityFinding("同文", blocking=False),
    )
    methods: tuple[ParseMethod, ...] = ("rules", "ocr", "llm")
    for method in methods:
        verdict = evaluate_candidate(balanced, method, lambda _: findings)
        assert isinstance(verdict, Rejected), method
        assert verdict.candidate is not None, method
        assert verdict.candidate.review_reasons == ("同文",), method
        assert verdict.candidate.parse_confidence == 1.0, method

    # Matching review text cannot authorize a bill with a blocking finding.
    pre_blocked = _result(
        total_amount=0,
        transactions=(),
        needs_review=True,
        findings=(QualityFinding("同文", blocking=True),),
    )
    assert isinstance(evaluate_candidate(pre_blocked, "rules"), Rejected)

    # Text copies of findings never change which ones block.
    advisory = QualityFinding("讀不到帳單摘要，未執行摘要勾稽", blocking=False)
    blocking = QualityFinding(str(advisory.reason), blocking=True)
    assessed = assess_parse_result(
        _result(findings=(blocking,), needs_review=True), method="rules"
    )
    assert assessed.result.findings == (blocking,)
    assert assessed.result.review_reasons == (advisory.reason,)
    assert assessed.acceptable is False


def test_statement_balance_summary_consistency_and_carried_balance_fallback() -> None:
    # Summary self-consistency passes and fails, reporting both values on mismatch.
    passed = assess_parse_result(
        _result(
            transactions=(TransactionItem(date(2026, 3, 1), "全聯", 70),),
            statement_balance=_balance(
                carried_balance=20, new_charges=70, other_charges=10
            ),
        ),
        method="rules",
    ).result
    assert passed.needs_review is False

    failed = assess_parse_result(
        _result(
            total_amount=100,
            transactions=(TransactionItem(date(2026, 3, 1), "全聯", 70),),
            statement_balance=_balance(
                carried_balance=21, new_charges=70, other_charges=10
            ),
        ),
        method="rules",
    ).result
    assert failed.needs_review is True

    mismatch_assessed = assess_parse_result(
        _result(
            total_amount=101,
            statement_balance=_balance(
                carried_balance=20, new_charges=70, other_charges=10
            ),
        ),
        method="rules",
    )
    assert mismatch_assessed.result.needs_review is True
    assert any(
        reason.startswith("摘要勾稽不符") and "100" in reason and "101" in reason
        for reason in mismatch_assessed.result.review_reasons
    )
    assert mismatch_assessed.acceptable is False

    # Summary without new_charges uses carried_balance + detail transactions.
    carried_pass = assess_parse_result(
        _result(
            total_amount=75,
            transactions=(TransactionItem(date(2026, 3, 1), "退款", -5),),
            statement_balance=_balance(
                carried_balance=80, new_charges=None, other_charges=0
            ),
        ),
        method="rules",
    ).result
    carried_fail = assess_parse_result(
        _result(
            total_amount=75,
            transactions=(TransactionItem(date(2026, 3, 1), "退款", -4),),
            statement_balance=_balance(
                carried_balance=80, new_charges=None, other_charges=0
            ),
        ),
        method="rules",
    ).result
    assert carried_pass.needs_review is False
    assert carried_fail.needs_review is True
    assert any(
        "結轉餘額與交易明細" in reason and "76" in reason and "75" in reason
        for reason in carried_fail.review_reasons
    )


def test_statement_balance_detail_and_payment_reconciliation() -> None:
    # Detail sum counts refunds and installments.
    transactions = (
        TransactionItem(date(2026, 3, 1), "全聯", 200),
        TransactionItem(date(2026, 3, 2), "退款", -40),
        TransactionItem(date(2026, 3, 3), "分期本金 第 2/12 期", 50),
    )
    detail_pass = assess_parse_result(
        _result(
            total_amount=200,
            transactions=transactions,
            statement_balance=_balance(carried_balance=-10, new_charges=210),
        ),
        method="rules",
    ).result
    detail_fail = assess_parse_result(
        _result(
            total_amount=200,
            transactions=transactions,
            statement_balance=_balance(carried_balance=-10, new_charges=211),
        ),
        method="rules",
    ).result
    assert detail_pass.needs_review is False
    assert detail_fail.needs_review is True
    assert any(
        "交易明細合計 210" in reason and "本期新增 211" in reason
        for reason in detail_fail.review_reasons
    )

    # Payment rows are reconciled against payments_received, skipped when None.
    payment = TransactionItem(date(2026, 3, 4), "本行自動扣繳", -30)
    charge = TransactionItem(date(2026, 3, 5), "全聯", 100)
    pay_match = assess_parse_result(
        _result(
            total_amount=70,
            bank_code="CATHAY",
            transactions=(payment, charge),
            statement_balance=_balance(
                carried_balance=-30, new_charges=100, payments_received=30
            ),
        ),
        method="rules",
    ).result
    pay_mismatch = assess_parse_result(
        _result(
            total_amount=70,
            bank_code="CATHAY",
            transactions=(payment, charge),
            statement_balance=_balance(
                carried_balance=-30, new_charges=100, payments_received=29
            ),
        ),
        method="rules",
    ).result
    pay_skipped = assess_parse_result(
        _result(
            total_amount=100,
            bank_code="CTBC",
            transactions=(charge,),
            statement_balance=_balance(
                carried_balance=0, new_charges=100, payments_received=None
            ),
        ),
        method="rules",
    ).result
    assert pay_match.needs_review is False
    assert pay_mismatch.needs_review is True
    assert any(
        "繳款列合計" in reason and "30" in reason and "29" in reason
        for reason in pay_mismatch.review_reasons
    )
    assert pay_skipped.needs_review is False


def test_statement_balance_zero_transactions_and_negative_carried_balance() -> None:
    overpayment = assess_parse_result(
        _result(
            total_amount=40,
            transactions=(TransactionItem(date(2026, 3, 1), "全聯", 50),),
            statement_balance=_balance(carried_balance=-10, new_charges=50),
        ),
        method="rules",
    ).result
    missing_detail = assess_parse_result(
        _result(
            total_amount=40,
            transactions=(),
            statement_balance=_balance(carried_balance=-10, new_charges=50),
        ),
        method="rules",
    ).result
    assert overpayment.needs_review is False
    assert missing_detail.needs_review is True

    # StatementBalance is one applicable check even with zero transactions.
    zero_ok = _result(
        total_amount=0,
        transactions=(),
        statement_balance=_balance(carried_balance=0, new_charges=0),
    )
    assert isinstance(evaluate_candidate(zero_ok, "rules"), Accepted)
    zero_mismatch = _result(
        total_amount=1, transactions=(), statement_balance=zero_ok.statement_balance
    )
    rejected = evaluate_candidate(zero_mismatch, "rules")
    assert isinstance(rejected, Rejected)
    assert rejected.candidate is not None
    assert rejected.candidate.parse_confidence == 0.7


def test_negative_total_overpayment_and_ocr_credit_balance() -> None:
    for total_amount, carried, new_charges, txn_amount in [
        (-63, 0, -63, -63),
        (-500, 0, -500, -500),
    ]:
        result = _result(
            bank_code="ESUN",
            total_amount=total_amount,
            transactions=(TransactionItem(date(2026, 3, 10), "退款商店", txn_amount),),
            statement_balance=_balance(
                carried_balance=carried, new_charges=new_charges
            ),
        )
        assessment = assess_parse_result(result, method="rules")
        assert assessment.field_score == 1.0, total_amount
        assert assessment.check_score == 1.0, total_amount
        assert assessment.result.parse_confidence == 1.0, total_amount
        assert assessment.result.needs_review is False, total_amount
        assert assessment.result.review_reasons == (), total_amount
        assert assessment.acceptable is True, total_amount

    # OCR negative credit balance with no transactions is acceptable.
    credit = assess_parse_result(
        _result(total_amount=-63, transactions=()), method="ocr"
    )
    assert credit.result.parse_confidence == 0.95
    assert credit.acceptable is True


def test_foreign_currency_balance_accepts_valid_and_rejects_invalid_currency() -> None:
    balance = ForeignCurrencyBalance(
        currency="USD",
        total_amount=Decimal("-50.00"),
        min_payment=None,
    )
    assert balance.currency == "USD"
    assert balance.total_amount == Decimal("-50.00")
    assert balance.min_payment is None

    for bad_currency in ("", "TWD", "jpy", "US", "USDT", "123", None):
        with pytest.raises(ValueError, match="Invalid foreign currency"):
            ForeignCurrencyBalance(
                currency=bad_currency,  # type: ignore[arg-type]
                total_amount=Decimal("12.34"),
            )


def test_foreign_currency_balance_rejects_invalid_amounts() -> None:
    bad_amounts: tuple[object, ...] = (
        12.34,
        100,
        "12.34",
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
    )
    for bad_amount in bad_amounts:
        with pytest.raises(ValueError, match="Invalid foreign total_amount"):
            ForeignCurrencyBalance(
                currency="USD",
                total_amount=bad_amount,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="Invalid foreign min_payment"):
            ForeignCurrencyBalance(
                currency="USD",
                total_amount=Decimal("12.34"),
                min_payment=bad_amount,  # type: ignore[arg-type]
            )


def test_missing_due_date_requires_full_no_payment_due_evidence() -> None:
    for total_amount in (0, -120):
        assessed = assess_parse_result(
            _result(total_amount=total_amount, due_date=None, no_payment_due=True),
            method="rules",
        )
        assert not any("due_date" in r for r in assessed.result.review_reasons), (
            total_amount
        )
        assert "交易日期超過繳費截止日" not in assessed.result.review_reasons, (
            total_amount
        )
        assert assessed.acceptable is True, total_amount

    invalid_cases: list[tuple[str, dict[str, object]]] = [
        ("no-bank-notice", {"total_amount": 0}),
        ("amount-still-owed", {"total_amount": 100, "no_payment_due": True}),
        (
            "no-transactions",
            {"total_amount": 0, "no_payment_due": True, "transactions": ()},
        ),
    ]
    for label, overrides in invalid_cases:
        assessed = assess_parse_result(
            _result(due_date=None, **overrides), method="rules"
        )
        assert "必要欄位 due_date 無效" in assessed.result.review_reasons, label
        assert assessed.acceptable is False, label


def test_bill_parse_result_schema_contract_and_due_date_requirement() -> None:
    schema_path = (
        Path(__file__).resolve().parents[4] / "schemas/bill_parse_result.schema.json"
    )
    checked_in = json.loads(schema_path.read_text())
    assert checked_in == BillParseResultSchema.model_json_schema()
    assert "statement_balance" not in BillParseResultSchema.model_fields

    for label, overrides in [
        ("null-due-date", {"due_date": None}),
        ("claims-notice", {"due_date": None, "no_payment_due": True}),
    ]:
        payload: dict[str, object] = {
            "bank_code": "CTBC",
            "billing_month": "2026-03",
            "total_amount": 0,
            "transactions": [],
            **overrides,
        }
        with pytest.raises(ValidationError):
            BillParseResultSchema.model_validate(payload)
        assert label
