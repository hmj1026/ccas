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


def test_existing_parser_defaults_are_rules_and_full_confidence() -> None:
    result = _result()

    assert result.parse_method == "rules"
    assert result.parse_confidence == 1.0
    assert result.needs_review is False
    assert result.review_reasons == ()


def test_missing_bill_summary_metadata_does_not_change_parse_assessment() -> None:
    result = _result(statement_balance=StatementBalance(0, 100))

    assert result.min_payment is None
    assert result.closing_date is None
    assessment = assess_parse_result(result, method=result.parse_method)
    assert assessment.result.needs_review is False
    assert assessment.result.parse_confidence == 1.0


def test_three_of_four_fields_rounds_half_up_to_083() -> None:
    result = _result(bank_code="")

    assessment = assess_parse_result(result, method=result.parse_method)

    assert assessment.field_score == 0.75
    assert assessment.check_score == 1.0
    assert assessment.result.parse_confidence == 0.83
    assert assessment.result.needs_review is True
    assert "bank_code" in " ".join(assessment.result.review_reasons)
    assert PARSE_CONFIDENCE_THRESHOLD == 0.85


def test_cross_check_failure_requires_review() -> None:
    result = _result(total_amount=101, parse_method="ocr")

    assessment = assess_parse_result(result, method=result.parse_method)
    finalized_assessed = assess_parse_result(result, method="ocr")
    finalized = finalized_assessed.result

    assert assessment.result.parse_confidence == 0.9
    assert assessment.result.needs_review is True
    assert any("總額" in reason for reason in assessment.result.review_reasons)
    assert "交易明細加總與帳單總額不一致" in finalized.review_reasons
    assert finalized_assessed.acceptable is False


def test_rules_finalization_marks_missing_statement_balance_non_blocking() -> None:
    result_assessed = assess_parse_result(_result(total_amount=101), method="rules")
    result = result_assessed.result

    assert result.parse_confidence == 1.0
    assert result.needs_review is True
    assert result.review_reasons == ("讀不到帳單摘要，未執行摘要勾稽",)
    assert result.findings[0].blocking is False
    assert result_assessed.acceptable is True


def test_llm_finalization_keeps_sum_check() -> None:
    result = assess_parse_result(_result(total_amount=101), method="llm").result

    assert result.parse_confidence == 0.9
    assert "交易明細加總與帳單總額不一致" in result.review_reasons


def test_parser_review_reason_survives_finalization_and_is_persistable() -> None:
    reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
    result = _result(
        statement_balance=StatementBalance(0, 100),
    )
    finalized_assessed = assess_parse_result(
        result,
        method="rules",
        bank_checks=lambda _: (QualityFinding(reason, blocking=False),),
    )

    finalized = finalized_assessed.result

    assert finalized.parse_confidence == 1.0
    assert finalized.needs_review is True
    assert finalized.review_reasons == (reason,)
    assert finalized_assessed.acceptable is True


def test_non_blocking_reason_does_not_override_an_assessment_failure() -> None:
    reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
    result = _result(
        total_amount=101,
    )
    finalized_assessed = assess_parse_result(
        result,
        method="ocr",
        bank_checks=lambda _: (QualityFinding(reason, blocking=False),),
    )

    finalized = finalized_assessed.result

    assert finalized.needs_review is True
    assert len(finalized.review_reasons) == 2
    assert finalized_assessed.acceptable is False


def test_payment_row_is_excluded_when_remaining_transactions_match_total() -> None:
    result = _result(
        bank_code="CATHAY",
        total_amount=130,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 8),
                merchant="本行自動扣繳",
                amount=-30,
            ),
            TransactionItem(trans_date=date(2026, 3, 9), merchant="全聯", amount=100),
            TransactionItem(
                trans_date=date(2026, 3, 10), merchant="便利商店", amount=50
            ),
            TransactionItem(
                trans_date=date(2026, 3, 11), merchant="退款商店", amount=-20
            ),
        ),
    )

    assessment = assess_parse_result(result, method="ocr")

    assert assessment.result.needs_review is False
    assert assessment.result.review_reasons == ()


def test_payment_row_does_not_hide_a_mismatch_in_the_remaining_transactions() -> None:
    result = _result(
        bank_code="CATHAY",
        total_amount=131,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 8),
                merchant="本行自動扣繳",
                amount=-30,
            ),
            TransactionItem(trans_date=date(2026, 3, 9), merchant="全聯", amount=100),
            TransactionItem(
                trans_date=date(2026, 3, 10), merchant="便利商店", amount=50
            ),
            TransactionItem(
                trans_date=date(2026, 3, 11), merchant="退款商店", amount=-20
            ),
        ),
    )

    assessment = assess_parse_result(result, method="ocr")

    assert assessment.result.needs_review is True
    assert "交易明細加總與帳單總額不一致" in assessment.result.review_reasons


def test_same_payment_text_under_another_bank_still_counts_in_sum_check() -> None:
    result = _result(
        bank_code="CTBC",
        total_amount=100,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 8),
                merchant="本行自動扣繳",
                amount=-30,
            ),
            TransactionItem(trans_date=date(2026, 3, 9), merchant="全聯", amount=100),
        ),
    )

    assessment = assess_parse_result(result, method="ocr")

    assert assessment.result.needs_review is True
    assert "交易明細加總與帳單總額不一致" in assessment.result.review_reasons


def test_only_payment_row_with_zero_total_passes_sum_check() -> None:
    result = _result(
        bank_code="CATHAY",
        total_amount=0,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 8),
                merchant="本行自動扣繳",
                amount=-30,
            ),
        ),
    )

    assessment = assess_parse_result(result, method="ocr")

    assert assessment.result.needs_review is False
    assert assessment.result.review_reasons == ()


def test_cathay_nonzero_total_without_transactions_requires_review() -> None:
    result = _result(bank_code="CATHAY", transactions=())
    findings = CathayV1Parser().quality_checks(result)

    assert findings == (
        QualityFinding("CATHAY 帳單總額非零但未擷取到交易明細", blocking=True),
    )
    assessed = assess_parse_result(
        result, method="rules", bank_checks=CathayV1Parser().quality_checks
    )

    assert assessed.result.needs_review is True
    assert assessed.result.findings[0] == findings[0]
    assert assessed.acceptable is False


def test_rules_without_summary_and_empty_nonzero_result_requires_review() -> None:
    result = assess_parse_result(
        _result(bank_code="CTBC", transactions=()), method="rules"
    ).result

    assert result.needs_review is True
    assert "讀不到帳單摘要且沒有交易明細" in result.review_reasons


def test_cathay_zero_total_without_transactions_does_not_require_review() -> None:
    result = _result(bank_code="CATHAY", total_amount=0, transactions=())

    result = assess_parse_result(
        result, method="rules", bank_checks=CathayV1Parser().quality_checks
    ).result

    assert result.needs_review is False
    assert result.review_reasons == ()


def test_cathay_result_with_transactions_does_not_trigger_quality_finding() -> None:
    result = _result(bank_code="CATHAY")

    assert CathayV1Parser().quality_checks(result) == ()


def test_full_valid_result_is_acceptable_with_confidence_one() -> None:
    result_assessed = assess_parse_result(_result(), method="ocr")
    result = result_assessed.result

    assert result.parse_method == "ocr"
    assert result.parse_confidence == 1.0
    assert result.needs_review is False
    assert result.review_reasons == ()
    assert result_assessed.acceptable


def test_generated_schema_matches_checked_in_artifact() -> None:
    schema_path = (
        Path(__file__).resolve().parents[4] / "schemas/bill_parse_result.schema.json"
    )
    checked_in = json.loads(schema_path.read_text())

    assert checked_in == BillParseResultSchema.model_json_schema()
    assert "statement_balance" not in BillParseResultSchema.model_fields


def _balance(**overrides: int | None) -> StatementBalance:
    values: dict[str, int | None] = {
        "carried_balance": 0,
        "new_charges": 100,
        "other_charges": 0,
        "payments_received": None,
    }
    values.update(overrides)
    return StatementBalance(**values)  # type: ignore[arg-type]


def test_statement_balance_summary_self_consistency_passes_and_fails() -> None:
    passed = assess_parse_result(
        _result(
            transactions=(TransactionItem(date(2026, 3, 1), "全聯", 70),),
            statement_balance=_balance(
                carried_balance=20, new_charges=70, other_charges=10
            ),
        ),
        method="rules",
    ).result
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

    assert passed.needs_review is False
    assert failed.needs_review is True


def test_statement_balance_self_consistency_failure_reports_both_values() -> None:
    result_assessed = assess_parse_result(
        _result(
            total_amount=101,
            statement_balance=_balance(
                carried_balance=20, new_charges=70, other_charges=10
            ),
        ),
        method="rules",
    )
    result = result_assessed.result

    assert result.needs_review is True
    assert any(
        reason.startswith("摘要勾稽不符") and "100" in reason and "101" in reason
        for reason in result.review_reasons
    )
    assert result_assessed.acceptable is False


def test_summary_detail_sum_counts_refunds_and_installments() -> None:
    transactions = (
        TransactionItem(date(2026, 3, 1), "全聯", 200),
        TransactionItem(date(2026, 3, 2), "退款", -40),
        TransactionItem(date(2026, 3, 3), "分期本金 第 2/12 期", 50),
    )
    passing = assess_parse_result(
        _result(
            total_amount=200,
            transactions=transactions,
            statement_balance=_balance(carried_balance=-10, new_charges=210),
        ),
        method="rules",
    ).result
    failing = assess_parse_result(
        _result(
            total_amount=200,
            transactions=transactions,
            statement_balance=_balance(carried_balance=-10, new_charges=211),
        ),
        method="rules",
    ).result

    assert passing.needs_review is False
    assert failing.needs_review is True
    assert any(
        "交易明細合計 210" in reason and "本期新增 211" in reason
        for reason in failing.review_reasons
    )


def test_statement_balance_payment_rows_are_checked_and_none_is_skipped() -> None:
    payment = TransactionItem(date(2026, 3, 4), "本行自動扣繳", -30)
    charge = TransactionItem(date(2026, 3, 5), "全聯", 100)
    matching = assess_parse_result(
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
    mismatched = assess_parse_result(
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
    skipped = assess_parse_result(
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

    assert matching.needs_review is False
    assert mismatched.needs_review is True
    assert any(
        "繳款列合計" in reason and "30" in reason and "29" in reason
        for reason in mismatched.review_reasons
    )
    assert skipped.needs_review is False


def test_summary_without_new_charges_uses_carried_balance() -> None:
    result = assess_parse_result(
        _result(
            total_amount=75,
            transactions=(TransactionItem(date(2026, 3, 1), "退款", -5),),
            statement_balance=_balance(
                carried_balance=80, new_charges=None, other_charges=0
            ),
        ),
        method="rules",
    ).result
    failed = assess_parse_result(
        _result(
            total_amount=75,
            transactions=(TransactionItem(date(2026, 3, 1), "退款", -4),),
            statement_balance=_balance(
                carried_balance=80, new_charges=None, other_charges=0
            ),
        ),
        method="rules",
    ).result

    assert result.needs_review is False
    assert failed.needs_review is True
    assert any(
        "結轉餘額與交易明細" in reason and "76" in reason and "75" in reason
        for reason in failed.review_reasons
    )


def test_statement_balance_checks_zero_transactions_and_negative_carried_balance() -> (
    None
):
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


def test_statement_balance_is_one_applicable_check_even_with_no_transactions() -> None:
    result = _result(
        total_amount=0,
        transactions=(),
        statement_balance=_balance(carried_balance=0, new_charges=0),
    )

    assert isinstance(evaluate_candidate(result, "rules"), Accepted)
    mismatch = _result(
        total_amount=1, transactions=(), statement_balance=result.statement_balance
    )
    rejected = evaluate_candidate(mismatch, "rules")
    assert isinstance(rejected, Rejected)
    assert rejected.candidate is not None
    assert rejected.candidate.parse_confidence == 0.7


def test_rules_without_summary_have_blocking_or_non_blocking_reasons_by_rows() -> None:
    empty_nonzero = assess_parse_result(
        _result(total_amount=100, transactions=(), statement_balance=None),
        method="rules",
    ).result
    with_rows_assessed = assess_parse_result(
        _result(statement_balance=None), method="rules"
    )
    with_rows = with_rows_assessed.result
    empty_zero = assess_parse_result(
        _result(total_amount=0, transactions=(), statement_balance=None), method="rules"
    ).result

    assert empty_nonzero.needs_review is True
    assert "讀不到帳單摘要且沒有交易明細" in empty_nonzero.review_reasons
    assert with_rows.needs_review is True
    assert with_rows.parse_confidence == 1.0
    assert with_rows.review_reasons == ("讀不到帳單摘要，未執行摘要勾稽",)
    assert with_rows.findings[0].blocking is False
    assert with_rows_assessed.acceptable is True
    assert empty_zero.needs_review is False
    assert empty_zero.review_reasons == ()


@pytest.mark.parametrize("method", ["ocr", "llm"])
def test_ocr_and_llm_without_summary_keep_detail_sum_check(method: str) -> None:
    result = assess_parse_result(_result(total_amount=101), method=method).result  # type: ignore[arg-type]

    assert result.parse_confidence == 0.9
    assert result.needs_review is True
    assert "交易明細加總與帳單總額不一致" in result.review_reasons


@pytest.mark.parametrize(
    ("total_amount", "carried_balance", "new_charges", "txn_amount"),
    [
        (-63, 0, -63, -63),
        (-500, 0, -500, -500),
    ],
)
def test_negative_total_amount_overpayment_is_valid_and_acceptable(
    total_amount: int, carried_balance: int, new_charges: int, txn_amount: int
) -> None:
    result = _result(
        bank_code="ESUN",
        total_amount=total_amount,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 10),
                merchant="退款商店",
                amount=txn_amount,
            ),
        ),
        statement_balance=_balance(
            carried_balance=carried_balance, new_charges=new_charges
        ),
    )

    assessment = assess_parse_result(result, method="rules")

    assert assessment.field_score == 1.0
    assert assessment.check_score == 1.0
    assert assessment.result.parse_confidence == 1.0
    assert assessment.result.needs_review is False
    assert assessment.result.review_reasons == ()
    assert assessment.acceptable is True


def test_bool_total_amount_is_invalid() -> None:
    result = _result(total_amount=True)

    assessment = assess_parse_result(result, method=result.parse_method)

    assert assessment.field_score == 0.75
    assert assessment.result.needs_review is True
    assert any("total_amount" in reason for reason in assessment.result.review_reasons)


def test_negative_total_without_summary_and_without_transactions_requires_review() -> (
    None
):
    result_assessed = assess_parse_result(
        _result(total_amount=-500, transactions=(), statement_balance=None),
        method="rules",
    )
    result = result_assessed.result

    assert result.needs_review is True
    assert "讀不到帳單摘要且沒有交易明細" in result.review_reasons
    assert result_assessed.acceptable is False


@pytest.mark.parametrize("bad_currency", ["", "TWD", "jpy", "US", "USDT", "123", None])
def test_foreign_currency_balance_rejects_invalid_currency(
    bad_currency: object,
) -> None:
    with pytest.raises(ValueError, match="Invalid foreign currency"):
        ForeignCurrencyBalance(
            currency=bad_currency,  # type: ignore[arg-type]
            total_amount=Decimal("12.34"),
        )


@pytest.mark.parametrize(
    "bad_amount",
    [12.34, 100, "12.34", Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")],
)
def test_foreign_currency_balance_rejects_invalid_amounts(
    bad_amount: object,
) -> None:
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


def test_foreign_currency_balance_accepts_exact_decimal_and_none_min_payment() -> None:
    balance = ForeignCurrencyBalance(
        currency="USD",
        total_amount=Decimal("-50.00"),
        min_payment=None,
    )
    assert balance.currency == "USD"
    assert balance.total_amount == Decimal("-50.00")
    assert balance.min_payment is None


@pytest.mark.parametrize("method", ["rules", "ocr", "llm"])
def test_blocking_finding_survives_identical_advisory_message(
    method: ParseMethod,
) -> None:
    raw = _result(statement_balance=StatementBalance(0, 100))
    findings = (
        QualityFinding("同文", blocking=True),
        QualityFinding("同文", blocking=False),
    )
    verdict = evaluate_candidate(raw, method, lambda _: findings)
    assert isinstance(verdict, Rejected)
    candidate = verdict.candidate
    assert candidate is not None
    assert candidate.review_reasons == ("同文",)
    assert candidate.parse_confidence == 1.0


@pytest.mark.parametrize("method", ["rules", "ocr", "llm"])
def test_bill_bank_findings_precede_confidence(method: ParseMethod) -> None:
    raw = _result(statement_balance=StatementBalance(0, 100))
    finding = QualityFinding("銀行檢查", blocking=False)
    accepted = evaluate_candidate(raw, method, lambda _: (finding,))
    assert isinstance(accepted, Accepted)
    assert accepted.candidate.parse_confidence == 1.0

    invalid = _result(billing_month="2026-13")
    rejected = evaluate_candidate(invalid, method, lambda _: (finding,))
    assert isinstance(rejected, Rejected)
    assert rejected.candidate is not None
    assert rejected.candidate.review_reasons[0] == finding.reason


def test_matching_review_text_cannot_authorize_a_bill() -> None:
    raw = _result(
        total_amount=0,
        transactions=(),
        needs_review=True,
        findings=(QualityFinding("同文", blocking=True),),
    )
    assert isinstance(evaluate_candidate(raw, "rules"), Rejected)


def test_blocking_flag_survives_reason_text_conversion() -> None:
    """Text copies of findings never change which ones block."""
    advisory = QualityFinding("讀不到帳單摘要，未執行摘要勾稽", blocking=False)
    blocking = QualityFinding(str(advisory.reason), blocking=True)
    raw = _result(findings=(blocking,), needs_review=True)

    assessed = assess_parse_result(raw, method="rules")

    assert assessed.result.findings == (blocking,)
    assert assessed.result.review_reasons == (advisory.reason,)
    assert assessed.acceptable is False


def test_ocr_candidate_with_negative_credit_balance_is_acceptable() -> None:
    """A negative amount is a valid credit balance only when it was read."""
    credit = assess_parse_result(
        _result(total_amount=-63, transactions=()), method="ocr"
    )

    assert credit.result.parse_confidence == 0.95
    assert credit.acceptable is True


@pytest.mark.parametrize("total_amount", [0, -120])
def test_missing_due_date_with_no_payment_due_evidence_is_valid(
    total_amount: int,
) -> None:
    result_assessed = assess_parse_result(
        _result(total_amount=total_amount, due_date=None, no_payment_due=True),
        method="rules",
    )
    result = result_assessed.result

    assert not any("due_date" in reason for reason in result.review_reasons)
    assert "交易日期超過繳費截止日" not in result.review_reasons
    assert result_assessed.acceptable is True


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"total_amount": 0}, id="no-bank-notice"),
        pytest.param(
            {"total_amount": 100, "no_payment_due": True}, id="amount-still-owed"
        ),
        pytest.param(
            {"total_amount": 0, "no_payment_due": True, "transactions": ()},
            id="no-transactions",
        ),
    ],
)
def test_missing_due_date_without_full_evidence_is_invalid(
    overrides: dict[str, object],
) -> None:
    result_assessed = assess_parse_result(
        _result(due_date=None, **overrides), method="rules"
    )
    result = result_assessed.result

    assert "必要欄位 due_date 無效" in result.review_reasons
    assert result_assessed.acceptable is False


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"due_date": None}, id="null-due-date"),
        pytest.param({"due_date": None, "no_payment_due": True}, id="claims-notice"),
    ],
)
def test_llm_schema_still_requires_a_due_date(overrides: dict[str, object]) -> None:
    payload: dict[str, object] = {
        "bank_code": "CTBC",
        "billing_month": "2026-03",
        "total_amount": 0,
        "transactions": [],
        **overrides,
    }

    with pytest.raises(ValidationError):
        BillParseResultSchema.model_validate(payload)


def test_due_date_min_is_invalid() -> None:
    """``date.min`` (e.g. ``"0001-01-01"`` from LLM JSON) is no real due date."""
    assessed = assess_parse_result(_result(due_date=date.min), method="rules")

    assert "必要欄位 due_date 無效" in assessed.result.review_reasons
    assert assessed.acceptable is False
