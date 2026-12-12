"""零結帳單定義與 gate 行為的跨銀行測試。"""

from __future__ import annotations

import inspect
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from ccas.parser.base import BankParser
from ccas.parser.candidate_gate import ZeroBalance, evaluate_rules
from ccas.parser.intake import ParserIntake
from ccas.parser.pages import StatementPages
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    ZeroBalanceStatement,
    is_zero_balance_statement,
)
from tests.unit.parser.conftest import (
    EXPECTED_UBOT_REAL_TOTAL_AMOUNT,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    UBOT_REAL_ZERO_BALANCE_TEXT,
    make_mock_page,
    parse_fixture_result,
)
from tests.unit.parser.test_esun_v1 import _make_parser as _make_esun_parser
from tests.unit.parser.test_esun_v1 import _parse_synthetic_text
from tests.unit.parser.test_intake import (
    FakeCannotParseParser,
    FakeOcrFallback,
    FakeParser,
    ParseSummary,
    _make_attachment,
    _make_intake,
    _make_parse_result,
    _ParserRegistry,
)
from tests.unit.parser.test_sinopac_v1 import _make_parser as _make_sinopac_parser
from tests.unit.parser.test_ubot_v1 import _make_parser as _make_ubot_parser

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

ZERO_BALANCE_BANK_CASES: list[tuple[str, BankParser, object]] = [
    (
        "ESUN",
        _make_esun_parser(),
        lambda parser: _parse_synthetic_text(parser, _ESUN_ZERO_BALANCE_TEXT),
    ),
    (
        "SINOPAC",
        _make_sinopac_parser(),
        lambda parser: parse_fixture_result(
            parser, [make_mock_page(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT)]
        ),
    ),
    (
        "UBOT",
        _make_ubot_parser(),
        lambda parser: parse_fixture_result(
            parser, [make_mock_page(UBOT_REAL_ZERO_BALANCE_TEXT)]
        ),
    ),
]


class TestZeroBalanceStatementDefinition:
    @pytest.mark.parametrize(
        ("bank_code", "parser", "run_parse"),
        ZERO_BALANCE_BANK_CASES,
        ids=[case[0] for case in ZERO_BALANCE_BANK_CASES],
    )
    def test_true_zero_balance_statement_raises_named_outcome(
        self, bank_code: str, parser: BankParser, run_parse
    ) -> None:
        del bank_code
        with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
            run_parse(parser)

    def test_definition_requires_zero_amounts_and_no_transactions(self) -> None:
        assert is_zero_balance_statement(
            ZeroBalanceEvidence((("TWD", 0),), transaction_count=0)
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence((("TWD", 0),), transaction_count=1)
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence((("TWD", 100),), transaction_count=0)
        )
        assert not is_zero_balance_statement(
            ZeroBalanceEvidence((), transaction_count=0)
        )


class TestWuXuJiaoKuanMarkerDoesNotAloneSkip:
    def test_sinopac_notice_with_nonzero_due_parses_despite_marker(self) -> None:
        text = SINOPAC_REAL_FIRST_PAGE_TEXT + (
            "※本期臺幣應繳總金額為「無需繳款」之說明文字\n"
        )
        parser = _make_sinopac_parser()
        result = parse_fixture_result(parser, [make_mock_page(text)])
        assert result.total_amount == 12_579

    def test_ubot_notice_with_nonzero_due_parses_despite_marker(self) -> None:
        parser = _make_ubot_parser()
        text = UBOT_REAL_SUMMARY_TEXT + "無需繳款\n"
        result = parse_fixture_result(parser, [make_mock_page(text)])
        assert result.total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT


class FakeZeroBalanceOutcomeParser(BankParser):
    def __init__(self, bank_code: str, version: str, skip_reason: str) -> None:
        self.bank_code = bank_code
        self.version = version
        self._skip_reason = skip_reason

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages):
        raise ZeroBalanceStatement(
            "zero-balance historical bill", reason=self._skip_reason
        )


def test_evaluate_rules_zero_balance_is_distinct_verdict() -> None:
    parser = FakeZeroBalanceOutcomeParser("CTBC", "v1", "測試略過原因")
    verdict = evaluate_rules(
        StatementPages((), "bill.pdf"), [parser], pdf_filename="bill.pdf"
    )
    assert isinstance(verdict, ZeroBalance)
    assert verdict.reason.endswith(": 測試略過原因")
    assert "zero-balance historical bill" in verdict.reason


def test_intake_skip_does_not_inspect_rejected_reason_substring() -> None:
    source = inspect.getsource(ParserIntake.process_one)
    assert '"zero-balance" in rules.reason' not in source


@pytest.mark.asyncio
async def test_rejected_with_zero_balance_substring_still_reaches_ocr() -> None:
    registry = _ParserRegistry()
    raw = replace(
        _make_parse_result(), review_reasons=("zero-balance",), needs_review=True
    )
    registry.register(FakeCannotParseParser("CTBC", "v1"))
    registry.register(FakeParser("CTBC", "v1", raw))
    calls: list[str] = []
    intake, _, persist = _make_intake(
        registry=registry, ocr_fallback=FakeOcrFallback(_make_parse_result(), calls)
    )
    await intake.process_one(
        AsyncMock(),
        _make_attachment(staged_path="CTBC/staged.pdf"),
        ParseSummary(),
        None,
    )
    assert calls == ["ocr"]
    assert persist.writes[0].result.parse_method == "ocr"
