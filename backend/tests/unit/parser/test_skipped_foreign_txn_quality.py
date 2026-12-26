"""Quality findings for deliberately skipped foreign-currency transaction rows."""

from datetime import date
from decimal import Decimal

from ccas.parser.result import (
    ForeignCurrencyBalance,
    ParseResult,
    QualityFinding,
    assess_parse_result,
)


def _skipped_foreign_findings(result: ParseResult):
    assessed = assess_parse_result(result, method="rules").result
    return tuple(f for f in assessed.findings if "外幣交易明細" in f.reason)


def _parse_result_with_skipped_foreign(*, bank_code: str, count: int) -> ParseResult:
    return ParseResult(
        bank_code=bank_code,
        billing_month="2026-03",
        total_amount=500,
        due_date=date(2026, 4, 15),
        transactions=(),
        skipped_foreign_txn_count=count,
    )


def test_assessment_uses_the_candidate_bank_code_without_bank_checks() -> None:
    result = _parse_result_with_skipped_foreign(bank_code="TEST", count=2)
    assert _skipped_foreign_findings(result) == (
        QualityFinding(
            "TEST 帳單含 2 筆外幣交易明細，但未擷取到外幣應繳餘額", blocking=False
        ),
    )


def test_skipped_foreign_txn_finding_none_when_count_zero() -> None:
    result = _parse_result_with_skipped_foreign(bank_code="SINOPAC", count=0)
    assert _skipped_foreign_findings(result) == ()


def test_skipped_foreign_txn_finding_none_when_foreign_balances_present() -> None:
    result = ParseResult(
        bank_code="ESUN",
        billing_month="2026-03",
        total_amount=500,
        due_date=date(2026, 4, 15),
        transactions=(),
        skipped_foreign_txn_count=2,
        foreign_balances=(
            ForeignCurrencyBalance(
                currency="JPY",
                total_amount=Decimal("1000"),
                min_payment=Decimal("500"),
            ),
        ),
    )
    assert _skipped_foreign_findings(result) == ()


def test_esun_and_sinopac_produce_same_skipped_foreign_finding_for_same_count() -> None:
    count = 3
    esun = _parse_result_with_skipped_foreign(bank_code="ESUN", count=count)
    sinopac = _parse_result_with_skipped_foreign(bank_code="SINOPAC", count=count)

    esun_findings = _skipped_foreign_findings(esun)
    sinopac_findings = _skipped_foreign_findings(sinopac)

    assert len(esun_findings) == len(sinopac_findings) == 1
    assert esun_findings[0].blocking is False
    assert sinopac_findings[0].blocking is False
    esun_reason = esun_findings[0].reason.replace("ESUN", "BANK")
    sinopac_reason = sinopac_findings[0].reason.replace("SINOPAC", "BANK")
    assert esun_reason == sinopac_reason
    assert str(count) in esun_findings[0].reason


def test_sinopac_assessment_emits_non_blocking_finding_for_foreign_block() -> None:
    from ccas.parser.banks.sinopac_v1 import SinopacV1Parser

    from .conftest import (
        SINOPAC_REAL_FIRST_PAGE_TEXT,
        make_mock_page,
        make_statement_pages,
    )

    parser = SinopacV1Parser()
    txn_text = "\n".join(
        [
            "臺幣",
            "消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額",
            "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000",
            "您的正卡，本期應繳金額合計 745",
            "美元",
            "11/29 11/29 0305 SHOP FOREIGN 10.00",
            "03/05 03/07 0305 AMAZON.CO.JP TOKYO JP 123.45 03/06 JP JPY 18,000.00",
            "您的正卡，本期應繳金額合計 123.45",
        ]
    )
    parsed = parser.parse(
        make_statement_pages(
            make_mock_page(SINOPAC_REAL_FIRST_PAGE_TEXT),
            make_mock_page(txn_text),
        )
    )
    finalized = assess_parse_result(parsed, method="rules").result
    findings = tuple(f for f in finalized.findings if "外幣交易明細" in f.reason)

    assert parsed.skipped_foreign_txn_count > 0
    assert len(findings) == 1
    assert findings[0] == QualityFinding(findings[0].reason, blocking=False)
    assert finalized.needs_review is True
    assert findings[0].reason in finalized.review_reasons


def test_sinopac_assessment_none_without_foreign_block() -> None:
    from ccas.parser.banks.sinopac_v1 import SinopacV1Parser

    from .conftest import (
        SINOPAC_FIRST_PAGE_TEXT,
        SINOPAC_TABLE_HEADER_ROW,
        SINOPAC_TRANSACTION_ROWS,
        make_mock_page,
        make_statement_pages,
    )

    parser = SinopacV1Parser()
    table = [SINOPAC_TABLE_HEADER_ROW, *SINOPAC_TRANSACTION_ROWS]
    parsed = parser.parse(
        make_statement_pages(make_mock_page(SINOPAC_FIRST_PAGE_TEXT, tables=[table]))
    )

    assert parsed.skipped_foreign_txn_count == 0
    assert _skipped_foreign_findings(parsed) == ()
