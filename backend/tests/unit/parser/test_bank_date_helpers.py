"""Public-parser characterization for transaction date completion."""

from __future__ import annotations

from datetime import date

import pytest

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.banks.ubot_v1 import UbotV1Parser
from ccas.parser.base import BankParser

from .conftest import make_mock_page, parse_fixture_transactions

_PARSERS = (
    CathayV1Parser,
    CtbcV1Parser,
    EsunV1Parser,
    FubonV1Parser,
    SinopacV1Parser,
    TaishinV1Parser,
    UbotV1Parser,
)
_TABLE_HEADER = ["交易日", "入帳日", "卡號末四碼", "交易說明", "金額"]


@pytest.mark.parametrize("parser_type", _PARSERS, ids=lambda cls: cls.bank_code)
def test_transaction_table_completes_cross_year_dates_through_parse(
    parser_type: type[BankParser],
) -> None:
    parser = parser_type()
    page = make_mock_page(
        "",
        tables=[[_TABLE_HEADER, ["12/25", "12/26", "1234", "商店", "100"]]],
    )
    transactions = parse_fixture_transactions(parser, [page], 2026, billing_month=1)

    assert len(transactions) == 1
    assert transactions[0].trans_date == date(2025, 12, 25)
    assert transactions[0].posting_date == date(2025, 12, 26)
