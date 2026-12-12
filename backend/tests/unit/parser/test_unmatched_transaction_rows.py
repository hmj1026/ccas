from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from ccas.parser.pages import StatementPage
from ccas.parser.unmatched_transaction_rows import (
    UnmatchedRowCounter,
    UnmatchedRowPolicy,
)

from .conftest import make_mock_page

_BANKS_DIR = Path(__file__).parents[3] / "src/ccas/parser/banks"
_REAL_LAYOUT_EXTRACTORS = {
    "cathay_v1.py": "_extract_transactions_text",
    "ctbc_v1.py": "_extract_transactions_roc",
    "esun_v1.py": "_extract_transactions_text",
    "fubon_v1.py": "_extract_transactions_text",
    "sinopac_v1.py": "_extract_transactions_text",
    "taishin_v1.py": "_extract_transactions_real",
    "ubot_v1.py": "_extract_transactions_real",
}
_SHARED_DETECTION_TOKENS = frozenset(
    {
        "iter_statement_lines",
        "UnmatchedRowCounter",
        "count_unmatched_date_led_lines",
        "_count_ctbc_unmatched_transaction_rows",
    }
)


def _policy() -> UnmatchedRowPolicy:
    import re

    dated = re.compile(r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\b")
    row = re.compile(r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\s+SHOP\s+100$")
    return UnmatchedRowPolicy(
        date_led=dated,
        row_recognized=lambda line: row.match(line) is not None,
    )


def test_unmatched_row_counter_increments_only_for_date_led_non_rows() -> None:
    counter = UnmatchedRowCounter(_policy())
    counter.observe("12/01 12/02 SHOP 100", matched_row=True)
    counter.observe("12/01 12/02 BROKEN ROW", matched_row=False)
    counter.observe("section header", matched_row=False)
    assert counter.count == 1


_Extractor = Callable[..., object]

_EXTRACTOR_CASES: dict[str, tuple[_Extractor, str]] = {}


def _load_extractor_cases() -> dict[str, tuple[_Extractor, str]]:
    if _EXTRACTOR_CASES:
        return _EXTRACTOR_CASES
    from ccas.parser.banks.cathay_v1 import _extract_transactions_text as cathay_extract
    from ccas.parser.banks.ctbc_v1 import _extract_transactions_roc as ctbc_extract
    from ccas.parser.banks.esun_v1 import _extract_transactions_text as esun_extract
    from ccas.parser.banks.fubon_v1 import _extract_transactions_text as fubon_extract
    from ccas.parser.banks.sinopac_v1 import (
        _extract_transactions_text as sinopac_extract,
    )
    from ccas.parser.banks.taishin_v1 import (
        _extract_transactions_real as taishin_extract,
    )
    from ccas.parser.banks.ubot_v1 import _extract_transactions_real as ubot_extract

    return {
        "UBOT": (ubot_extract, "12/01 12/02 MY MERCHANT NO AMOUNT COLUMN"),
        "TAISHIN": (taishin_extract, "114/03/01 114/03/02 UNPARSEABLE ROW"),
        "SINOPAC": (sinopac_extract, "12/01 12/02 UNPARSEABLE ROW"),
        "FUBON": (fubon_extract, "114/03/01 UNPARSEABLE 114/03/02 TWD"),
        "CATHAY": (cathay_extract, "03/01 03/02 UNPARSEABLE ROW"),
        "CTBC": (ctbc_extract, "115/03/01 115/03/02 UNPARSEABLE ROW"),
        "ESUN": (esun_extract, "03/01 03/02 UNPARSEABLE ROW"),
    }


_BANK_CODES = ("UBOT", "TAISHIN", "SINOPAC", "FUBON", "CATHAY", "CTBC", "ESUN")


@pytest.mark.parametrize("bank_code", _BANK_CODES)
def test_real_layout_extractor_counts_unmatched_date_led_line(
    bank_code: str,
) -> None:
    from ccas.parser.bill_summary import ExtractedTransactionRows

    extractor, bad_row = _load_extractor_cases()[bank_code]
    pages = cast(list[StatementPage], [make_mock_page(bad_row)])
    year, month = 2026, 3
    if bank_code == "CTBC":
        _, unmatched = cast(tuple[object, int], extractor(pages))
    elif bank_code == "UBOT":
        _, unmatched = cast(tuple[object, int], extractor(pages, year, month))
    elif bank_code == "TAISHIN":
        _, unmatched = cast(tuple[object, int], extractor(pages, year))
    else:
        extracted = extractor(pages, year, month)
        assert isinstance(extracted, ExtractedTransactionRows)
        unmatched = extracted.unmatched_row_count
    assert unmatched == 1


def _function_source(path: Path, name: str) -> str:
    text = path.read_text()
    module = ast.parse(text, filename=str(path))
    for node in ast.walk(module):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ):
            segment = ast.get_source_segment(text, node)
            assert segment is not None
            return segment
    raise AssertionError(f"{path.name} missing {name}")


@pytest.mark.parametrize(
    ("filename", "function_name"),
    tuple(_REAL_LAYOUT_EXTRACTORS.items()),
)
def test_real_layout_extractors_use_shared_unmatched_detection(
    filename: str,
    function_name: str,
) -> None:
    source = _function_source(_BANKS_DIR / filename, function_name)
    assert any(token in source for token in _SHARED_DETECTION_TOKENS), (
        f"{filename}:{function_name} must call shared unmatched-row detection"
    )
