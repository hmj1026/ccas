"""Tests for the parser result contract and generated schema."""

import json
from datetime import date
from pathlib import Path

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.result import (
    PARSE_CONFIDENCE_THRESHOLD,
    ParseResult,
    QualityFinding,
    TransactionItem,
    apply_quality_findings,
    assess_parse_result,
    finalize_parse_result,
    is_parse_result_acceptable,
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
    result = _result()

    assert result.min_payment is None
    assert result.closing_date is None
    assessment = assess_parse_result(result)
    assert assessment.needs_review is False
    assert assessment.parse_confidence == 1.0


def test_three_of_four_fields_rounds_half_up_to_083() -> None:
    result = _result(bank_code="")

    assessment = assess_parse_result(result)

    assert assessment.field_score == 0.75
    assert assessment.check_score == 1.0
    assert assessment.parse_confidence == 0.83
    assert assessment.needs_review is True
    assert "bank_code" in " ".join(assessment.review_reasons)
    assert PARSE_CONFIDENCE_THRESHOLD == 0.85


def test_cross_check_failure_requires_review() -> None:
    result = _result(total_amount=101)

    assessment = assess_parse_result(result)
    finalized = finalize_parse_result(result, method="ocr")

    assert assessment.parse_confidence == 0.9
    assert assessment.needs_review is True
    assert any("總額" in reason for reason in assessment.review_reasons)
    assert "交易明細加總與帳單總額不一致" in finalized.review_reasons
    assert is_parse_result_acceptable(finalized) is False


def test_sum_check_is_excluded_when_disabled() -> None:
    result = _result(total_amount=101)

    assessment = assess_parse_result(result, check_total_sum=False)

    assert assessment.check_score == 1.0
    assert assessment.parse_confidence == 1.0
    assert not any("加總" in reason for reason in assessment.review_reasons)


def test_rules_finalization_skips_sum_check() -> None:
    result = finalize_parse_result(_result(total_amount=101), method="rules")

    assert result.parse_confidence == 1.0
    assert result.needs_review is False
    assert result.review_reasons == ()


def test_llm_finalization_keeps_sum_check() -> None:
    result = finalize_parse_result(_result(total_amount=101), method="llm")

    assert result.parse_confidence == 0.9
    assert "交易明細加總與帳單總額不一致" in result.review_reasons


def test_parser_review_reason_survives_finalization_and_is_persistable() -> None:
    reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
    result = _result(
        needs_review=True,
        review_reasons=(reason,),
        non_blocking_review_reasons=(reason,),
    )

    finalized = finalize_parse_result(result, method="rules")

    assert finalized.parse_confidence == 1.0
    assert finalized.needs_review is True
    assert finalized.review_reasons == (reason,)
    assert is_parse_result_acceptable(finalized) is True


def test_non_blocking_reason_does_not_override_an_assessment_failure() -> None:
    reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
    result = _result(
        total_amount=101,
        needs_review=True,
        review_reasons=(reason,),
        non_blocking_review_reasons=(reason,),
    )

    finalized = finalize_parse_result(result, method="ocr")

    assert finalized.needs_review is True
    assert len(finalized.review_reasons) == 2
    assert is_parse_result_acceptable(finalized) is False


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

    assessment = finalize_parse_result(result, method="ocr")

    assert assessment.needs_review is False
    assert assessment.review_reasons == ()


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

    assessment = finalize_parse_result(result, method="ocr")

    assert assessment.needs_review is True
    assert "交易明細加總與帳單總額不一致" in assessment.review_reasons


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

    assessment = finalize_parse_result(result, method="ocr")

    assert assessment.needs_review is True
    assert "交易明細加總與帳單總額不一致" in assessment.review_reasons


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

    assessment = finalize_parse_result(result, method="ocr")

    assert assessment.needs_review is False
    assert assessment.review_reasons == ()


def test_cathay_nonzero_total_without_transactions_requires_review() -> None:
    result = _result(bank_code="CATHAY", transactions=())
    findings = CathayV1Parser().quality_checks(result)

    assert findings == (
        QualityFinding("CATHAY 帳單總額非零但未擷取到交易明細", blocking=True),
    )
    result = apply_quality_findings(result, findings)

    assert result.needs_review is True
    assert result.review_reasons == ("CATHAY 帳單總額非零但未擷取到交易明細",)
    assert result.non_blocking_review_reasons == ()


def test_non_cathay_zero_transactions_do_not_trigger_cathay_review_reason() -> None:
    result = finalize_parse_result(
        _result(bank_code="CTBC", transactions=()), method="rules"
    )

    assert result.needs_review is False
    assert result.review_reasons == ()


def test_cathay_zero_total_without_transactions_does_not_require_review() -> None:
    result = _result(bank_code="CATHAY", total_amount=0, transactions=())

    findings = CathayV1Parser().quality_checks(result)
    result = apply_quality_findings(result, findings)

    assert result.needs_review is False
    assert result.review_reasons == ()


def test_cathay_result_with_transactions_does_not_trigger_quality_finding() -> None:
    result = _result(bank_code="CATHAY")

    assert CathayV1Parser().quality_checks(result) == ()
    assert apply_quality_findings(result, ()) is result


def test_full_valid_result_is_acceptable_with_confidence_one() -> None:
    result = finalize_parse_result(_result(), method="ocr")

    assert result.parse_method == "ocr"
    assert result.parse_confidence == 1.0
    assert result.needs_review is False
    assert result.review_reasons == ()
    assert is_parse_result_acceptable(result)


def test_generated_schema_matches_checked_in_artifact() -> None:
    schema_path = (
        Path(__file__).resolve().parents[4] / "schemas/bill_parse_result.schema.json"
    )
    checked_in = json.loads(schema_path.read_text())

    assert checked_in == BillParseResultSchema.model_json_schema()
