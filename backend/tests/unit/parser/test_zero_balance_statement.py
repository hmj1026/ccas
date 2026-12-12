"""零結帳單定義與 gate 行為的跨銀行測試。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from unittest.mock import AsyncMock

import pytest

from ccas.parser.base import BankParser, DueDateNotFoundError, ParseError
from ccas.parser.candidate_gate import (
    Accepted,
    Rejected,
    ZeroBalance,
    evaluate_rules,
)
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult, StatementBalance, TransactionItem
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    ZeroBalanceStatement,
    is_zero_balance_statement,
)
from tests.unit.parser.conftest import (
    EXPECTED_UBOT_REAL_DUE_DATE,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_TABLE_HEADER_ROW,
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

_UBOT_ZERO_DUE_WITH_DUE_DATE_TEXT = UBOT_REAL_SUMMARY_TEXT.replace(
    "6,850 6,850", "0 0"
).replace("5,839 8,000", "0 0")


class TestZeroBalanceStatementDefinition:
    @pytest.mark.parametrize(
        ("make_parser", "text"),
        [
            (make_esun_parser, _ESUN_ZERO_BALANCE_TEXT),
            (make_sinopac_parser, SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT),
            (make_ubot_parser, UBOT_REAL_ZERO_BALANCE_TEXT),
        ],
        ids=["ESUN", "SINOPAC", "UBOT"],
    )
    def test_marker_or_summary_establishes_true_zero_balance(
        self, make_parser: Callable[[], BankParser], text: str
    ) -> None:
        with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
            parse_fixture_text(make_parser(), text)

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
                transaction_count=1,
                all_currency_amounts_due_established=True,
            )
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence(
                (("TWD", 100),),
                transaction_count=0,
                all_currency_amounts_due_established=True,
            )
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence(
                (),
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
    ("make_parser", "text"),
    [
        (make_sinopac_parser, SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT),
        (make_ubot_parser, UBOT_REAL_ZERO_BALANCE_TEXT),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_marker_zero_due_no_transactions_skips(
    make_parser: Callable[[], BankParser], text: str
) -> None:
    with pytest.raises(ZeroBalanceStatement):
        parse_fixture_text(make_parser(), text)


@pytest.mark.parametrize(
    ("make_parser", "text"),
    [
        (
            make_sinopac_parser,
            SINOPAC_REAL_FIRST_PAGE_TEXT
            + "※本期臺幣應繳總金額為「無需繳款」之說明文字\n",
        ),
        (make_ubot_parser, UBOT_REAL_SUMMARY_TEXT + "無需繳款\n"),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_marker_nonzero_due_parses_as_bill(
    make_parser: Callable[[], BankParser], text: str
) -> None:
    result = parse_fixture_text(make_parser(), text)
    assert result.total_amount > 0


@pytest.mark.parametrize(
    ("make_parser", "text", "expected_due"),
    [
        (make_sinopac_parser, _SINOPAC_ZERO_DUE_WITH_DUE_DATE_TEXT, date(2026, 5, 27)),
        (
            make_ubot_parser,
            _UBOT_ZERO_DUE_WITH_DUE_DATE_TEXT,
            EXPECTED_UBOT_REAL_DUE_DATE,
        ),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_no_marker_zero_due_with_due_date_parses_as_bill(
    make_parser: Callable[[], BankParser], text: str, expected_due: date
) -> None:
    result = parse_fixture_text(make_parser(), text)
    assert result.total_amount == 0
    assert result.due_date == expected_due


@pytest.mark.parametrize(
    ("make_parser", "run_parse"),
    [
        (
            make_sinopac_parser,
            lambda parser: parse_fixture_result(
                parser,
                [
                    make_mock_page(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT),
                    make_mock_page("03/05 03/05 悠遊卡自動加值 500\n"),
                ],
            ),
        ),
        (
            make_ubot_parser,
            lambda parser: parse_fixture_text(
                parser, UBOT_REAL_ZERO_BALANCE_TEXT + "12/30 12/26 某商店 TW 500\n"
            ),
        ),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_marker_zero_due_with_transaction_is_bill_without_due_date(
    make_parser: Callable[[], BankParser],
    run_parse: Callable[[BankParser], ParseResult],
) -> None:
    result = run_parse(make_parser())

    assert result.due_date is None
    assert result.no_payment_due is True
    assert result.total_amount == 0
    assert [item.amount for item in result.transactions] == [500]


def test_bill_without_due_date_passes_the_rules_gate() -> None:
    pages = StatementPages(
        (make_mock_page(UBOT_REAL_ZERO_BALANCE_TEXT + "12/30 12/26 某商店 TW 500\n"),),
        "ubot-fixture.pdf",
    )

    verdict = evaluate_rules(pages, [make_ubot_parser()], pdf_filename="ubot.pdf")

    assert isinstance(verdict, Accepted), verdict
    assert verdict.candidate.due_date is None
    assert len(verdict.candidate.transactions) == 1


def test_sinopac_missing_due_counts_table_transactions_not_text_only() -> None:
    """Regression: missing-due path must use table extraction, not text-only."""
    parser = make_sinopac_parser()
    summary = make_mock_page(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT)
    table_page = make_mock_page(
        "",
        tables=[
            [
                SINOPAC_TABLE_HEADER_ROW,
                ["03/01", "03/03", "5678", "全聯福利中心", "420"],
            ]
        ],
    )
    result = parse_fixture_result(parser, [summary, table_page])

    assert result.due_date is None
    assert [item.merchant for item in result.transactions] == ["全聯福利中心"]


def test_sinopac_marker_zero_due_skipped_foreign_rows_not_zero_balance() -> None:
    text = (
        "2021年5月 信用卡電子帳單\n"
        "您的結帳日2021/05/12 您的繳款截止日臺幣金額無需繳款\n"
        "臺幣 0 0 0 0 0 0 0\n"
        "美元\n"
        "03/05 03/05 4300 國外消費 1,000\n"
        "永豐銀行 信用卡\n"
    )
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        parse_fixture_text(make_sinopac_parser(), text)


@pytest.mark.parametrize(
    ("make_parser", "text"),
    [
        (
            make_sinopac_parser,
            SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT.replace(
                "臺幣 0 0 0 0 0 0 0", "臺幣 0 0 500 0 0 500 500"
            )
            + "03/05 03/05 悠遊卡自動加值 500\n",
        ),
        (
            make_ubot_parser,
            UBOT_REAL_ZERO_BALANCE_TEXT.replace("0 0 2,000,000", "500 500 2,000,000")
            + "12/30 12/26 某商店 TW 500\n",
        ),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_marker_with_positive_amount_due_and_no_due_date_still_fails(
    make_parser: Callable[[], BankParser], text: str
) -> None:
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        parse_fixture_text(make_parser(), text)


@pytest.mark.parametrize(
    ("make_parser", "text"),
    [
        (
            make_sinopac_parser,
            SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT.replace("無需繳款", "")
            + "03/05 03/05 悠遊卡自動加值 500\n",
        ),
        (
            make_ubot_parser,
            UBOT_REAL_ZERO_BALANCE_TEXT.replace("無需繳款\n", "")
            + "12/30 12/26 某商店 TW 500\n",
        ),
    ],
    ids=["SINOPAC", "UBOT"],
)
def test_zero_amount_due_without_marker_and_no_due_date_still_fails(
    make_parser: Callable[[], BankParser], text: str
) -> None:
    with pytest.raises(DueDateNotFoundError, match="找不到繳費截止日"):
        parse_fixture_text(make_parser(), text)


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
    assert (
        verdict.reason == "CTBC/v1: [Parse] zero-balance historical bill: 測試略過原因"
    )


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


def test_evaluate_rules_mixed_zero_balance_and_parse_error_is_rejected() -> None:
    class OtherParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "v2"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    verdict = evaluate_rules(
        StatementPages((), "bill.pdf"),
        [
            FakeZeroBalanceOutcomeParser("CTBC", "v1", "略過"),
            OtherParseErrorParser(),
        ],
        pdf_filename="bill.pdf",
    )
    assert isinstance(verdict, Rejected)
    assert "zero-balance historical bill" in verdict.reason
    assert "找不到帳單月份" in verdict.reason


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


@pytest.mark.asyncio
async def test_mixed_zero_balance_statement_and_parse_error_reaches_ocr() -> None:
    registry = _ParserRegistry()

    class OtherParseErrorParser(BankParser):
        bank_code = "CTBC"
        version = "v2"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    class ZeroBalanceParser(BankParser):
        bank_code = "CTBC"
        version = "v1"

        def can_parse(self, pages: StatementPages) -> bool:
            return True

        def parse(self, pages: StatementPages) -> ParseResult:
            raise ZeroBalanceStatement("zero-balance historical bill", reason="略過")

    registry.register(ZeroBalanceParser())
    registry.register(OtherParseErrorParser())
    registry.register(FakeCannotParseParser("CTBC", "v3"))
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
