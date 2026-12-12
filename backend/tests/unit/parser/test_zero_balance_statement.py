"""零結帳單定義與 gate 行為的跨銀行測試。"""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock

import pytest

from ccas.parser.base import BankParser, ParseError
from ccas.parser.candidate_gate import Accepted, Rejected, ZeroBalance, evaluate_rules
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult, StatementBalance, TransactionItem
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    ZeroBalanceStatement,
    is_zero_balance_statement,
)
from tests.unit.parser.conftest import (
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    UBOT_REAL_ZERO_BALANCE_TEXT,
    make_esun_parser,
    make_mock_page,
    make_sinopac_parser,
    make_ubot_parser,
    parse_fixture_result,
    parse_fixture_text,
)
from tests.unit.parser.test_intake import (
    FakeCannotParseParser,
    FakeOcrFallback,
    ParseSummary,
    _make_attachment,
    _make_intake,
    _make_parse_result,
    _ParserRegistry,
)

_ESUN_ZERO_BALANCE_TEXT = "\n".join(
    [
        "玉山 信用卡帳單",
        "這是您 2026年10月 信用卡帳單",
        "2026/12/07 7.88%",
        "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
        "TWD 0 0 0 0",
        "本期應繳總金額： TWD 0",
    ]
)

_SINOPAC_ZERO_DUE_WITH_DUE_DATE_TEXT = (
    "2026年5月 信用卡電子帳單\n"
    "您的結帳日2026/05/12 您的繳款截止日2026/05/27\n"
    "臺幣 0 0 0 0 0 0 0\n"
    "永豐銀行 信用卡\n"
)


class TestZeroBalanceStatementDefinition:
    @pytest.mark.parametrize(
        "make_parser",
        [make_esun_parser, make_sinopac_parser, make_ubot_parser],
        ids=["ESUN", "SINOPAC", "UBOT"],
    )
    def test_marker_or_summary_establishes_true_zero_balance(self, make_parser) -> None:
        parser = make_parser()
        if parser.bank_code == "ESUN":
            text = _ESUN_ZERO_BALANCE_TEXT
        elif parser.bank_code == "SINOPAC":
            text = SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT
        else:
            text = UBOT_REAL_ZERO_BALANCE_TEXT
        with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
            parse_fixture_text(parser, text)

    def test_definition_requires_zero_amounts_and_no_transactions(self) -> None:
        assert is_zero_balance_statement(
            ZeroBalanceEvidence(
                (("TWD", 0),),
                transaction_count=0,
                all_currency_amounts_due_established=True,
            )
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence(
                (("TWD", 0),),
                transaction_count=0,
                all_currency_amounts_due_established=False,
            )
        )
        assert is_zero_balance_statement(
            ZeroBalanceEvidence(
                (("TWD", 0),),
                transaction_count=0,
                all_currency_amounts_due_established=False,
                zero_balance_marker_present=True,
            )
        )


@pytest.mark.parametrize(
    ("bank_code", "make_parser", "run"),
    [
        (
            "SINOPAC",
            make_sinopac_parser,
            lambda p: parse_fixture_text(p, SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT),
        ),
        (
            "UBOT",
            make_ubot_parser,
            lambda p: parse_fixture_text(p, UBOT_REAL_ZERO_BALANCE_TEXT),
        ),
    ],
    ids=["SINOPAC", "UBOT"],
)
class TestMarkerBasedZeroBalanceOutcomes:
    def test_marker_zero_due_no_transactions_skips(
        self, bank_code: str, make_parser, run
    ) -> None:
        del bank_code
        with pytest.raises(ZeroBalanceStatement):
            run(make_parser())

    def test_marker_nonzero_due_parses_as_bill(
        self, bank_code: str, make_parser, run
    ) -> None:
        del bank_code, run
        parser = make_parser()
        if parser.bank_code == "SINOPAC":
            text = SINOPAC_REAL_FIRST_PAGE_TEXT + (
                "※本期臺幣應繳總金額為「無需繳款」之說明文字\n"
            )
        else:
            text = UBOT_REAL_SUMMARY_TEXT + "無需繳款\n"
        result = parse_fixture_text(parser, text)
        assert result.total_amount > 0

    def test_no_marker_zero_due_with_due_date_parses_as_bill(
        self, bank_code: str, make_parser, run
    ) -> None:
        del bank_code, run
        parser = make_parser()
        if parser.bank_code != "SINOPAC":
            pytest.skip("UBOT layout always uses marker fixture paths separately")
        result = parse_fixture_text(parser, _SINOPAC_ZERO_DUE_WITH_DUE_DATE_TEXT)
        assert result.total_amount == 0
        assert result.due_date == date(2026, 5, 27)

    def test_marker_zero_due_with_transaction_not_skipped(
        self, bank_code: str, make_parser, run
    ) -> None:
        del bank_code, run
        parser = make_parser()
        if parser.bank_code == "SINOPAC":
            summary = make_mock_page(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT)
            txn = make_mock_page("03/05 03/05 悠遊卡自動加值 500\n")
            with pytest.raises(ParseError, match="找不到繳費截止日"):
                parse_fixture_result(parser, [summary, txn])
        else:
            text = UBOT_REAL_ZERO_BALANCE_TEXT + "12/30 12/26 某商店 TW 500\n"
            with pytest.raises(ParseError, match="找不到繳費截止日"):
                parse_fixture_text(parser, text)

    def test_marker_zero_due_with_skipped_foreign_rows_not_zero_balance(
        self, bank_code: str, make_parser, run
    ) -> None:
        del bank_code, run
        parser = make_parser()
        if parser.bank_code != "SINOPAC":
            pytest.skip("foreign skip counting is SINOPAC-specific")
        text = (
            "2021年5月 信用卡電子帳單\n"
            "您的結帳日2021/05/12 您的繳款截止日臺幣金額無需繳款\n"
            "臺幣 0 0 0 0 0 0 0\n"
            "美元\n"
            "03/05 03/05 4300 國外消費 1,000\n"
            "永豐銀行 信用卡\n"
        )
        with pytest.raises(ParseError, match="找不到繳費截止日"):
            parse_fixture_text(parser, text)


class FakeZeroBalanceOutcomeParser(BankParser):
    def __init__(self, bank_code: str, version: str, skip_reason: str) -> None:
        self.bank_code = bank_code
        self.version = version
        self._skip_reason = skip_reason

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        raise ZeroBalanceStatement(
            "zero-balance historical bill", reason=self._skip_reason
        )


class FakeBillParser(BankParser):
    def __init__(self, bank_code: str, version: str, result: ParseResult) -> None:
        self.bank_code = bank_code
        self.version = version
        self._result = result

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        return self._result


def test_evaluate_rules_zero_balance_is_distinct_verdict() -> None:
    parser = FakeZeroBalanceOutcomeParser("CTBC", "v1", "測試略過原因")
    verdict = evaluate_rules(
        StatementPages((), "bill.pdf"), [parser], pdf_filename="bill.pdf"
    )
    assert isinstance(verdict, ZeroBalance)
    assert "zero-balance historical bill" in verdict.reason


def test_evaluate_rules_continues_after_zero_balance_for_later_parser() -> None:
    bill = ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=100,
        due_date=date(2026, 4, 15),
        transactions=(
            TransactionItem(trans_date=date(2026, 3, 1), merchant="測試", amount=100),
        ),
        statement_balance=StatementBalance(carried_balance=0, new_charges=100),
    )
    verdict = evaluate_rules(
        StatementPages((), "bill.pdf"),
        [
            FakeZeroBalanceOutcomeParser("CTBC", "v1", "略過"),
            FakeBillParser("CTBC", "v2", bill),
        ],
        pdf_filename="bill.pdf",
    )
    assert isinstance(verdict, Accepted)
    assert verdict.candidate.total_amount == 100


def test_evaluate_rules_plain_parse_error_zero_balance_is_rejected() -> None:
    class LegacyZeroBalanceParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "v1"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("zero-balance historical bill", reason="legacy tag")

    verdict = evaluate_rules(
        StatementPages((), "bill.pdf"),
        [LegacyZeroBalanceParseErrorParser()],
        pdf_filename="bill.pdf",
    )
    assert isinstance(verdict, Rejected)
    assert "zero-balance" in verdict.reason


@pytest.mark.asyncio
async def test_rejected_with_zero_balance_substring_still_reaches_ocr() -> None:
    registry = _ParserRegistry()

    class LegacyZeroBalanceParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "legacy"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("zero-balance historical bill", reason="legacy tag")

    registry.register(LegacyZeroBalanceParseErrorParser())
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    calls: list[str] = []
    intake, _, persist = _make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    summary = ParseSummary()
    await intake.process_one(
        AsyncMock(),
        _make_attachment(staged_path="CTBC/staged.pdf"),
        summary,
        None,
    )
    assert calls == ["ocr"]
    assert summary.skipped_count == 0
    assert persist.writes[0].result.parse_method == "ocr"
