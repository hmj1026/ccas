from __future__ import annotations

import ast
from pathlib import Path

import pytest

from ccas.shared.payment_rows import TransactionKind, classify_transaction

PAYMENT_ROWS = (
    ("CATHAY", "本行自動扣繳"),
    ("ESUN", "感謝您辦理本行自動轉帳繳款！"),
    ("TAISHIN", "您的付款已收到，謝謝您！"),
    ("TAISHIN", "台新自動扣款"),
    ("TAISHIN", "台新銀行帳戶自動轉帳扣繳台新信用 卡款"),
    ("TAISHIN", "Richart數位銀行繳款"),
    ("TAISHIN", "CASH PAYMENT TSB-DD"),
    ("SINOPAC", "永豐自扣已入帳，謝謝！"),
    ("FUBON", "自動扣繳"),
)

TAISHIN_NEGATIVE_SPENDING_ROWS = (
    "GR 卡年費減免",
    "街口晶緻卡年費減免",
    "隨意折_紅利折抵消費",
    "隨意折_台新Ｐｏｉｎｔ折抵消費",
    "折帳單_信用卡點數折抵消費",
    "折帳單_台新Ｐｏｉｎｔ折抵消費",
    "商店甲＠ＧｏＧｏ權益類數位加碼回饋",
    "海外當地餐飲回饋金",
)


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_known_negative_payment_rows_are_classified_as_payment(
    bank_code: str, merchant: str
) -> None:
    assert classify_transaction(bank_code, merchant, -1) is TransactionKind.PAYMENT


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_payment_classification_requires_matching_bank_and_negative_amount(
    bank_code: str, merchant: str
) -> None:
    assert classify_transaction("CTBC", merchant, -1) is TransactionKind.SPENDING
    assert classify_transaction(bank_code, merchant, 1) is TransactionKind.SPENDING


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_longer_payment_wording_is_spending(bank_code: str, merchant: str) -> None:
    assert classify_transaction(bank_code, f"{merchant} 備註", -1) is (
        TransactionKind.SPENDING
    )


def test_unknown_bank_and_unknown_payment_wording_are_spending() -> None:
    assert classify_transaction("UNKNOWN", "本行自動扣繳", -1) is (
        TransactionKind.SPENDING
    )
    assert classify_transaction("CATHAY", "本行自動扣款", -1) is (
        TransactionKind.SPENDING
    )


def test_esun_wording_without_fullwidth_exclamation_is_spending() -> None:
    assert classify_transaction("ESUN", "感謝您辦理本行自動轉帳繳款", -1) is (
        TransactionKind.SPENDING
    )


@pytest.mark.parametrize("merchant", TAISHIN_NEGATIVE_SPENDING_ROWS)
def test_taishin_negative_discount_and_reward_rows_remain_spending(
    merchant: str,
) -> None:
    assert classify_transaction("TAISHIN", merchant, -1) is TransactionKind.SPENDING


def test_surrounding_whitespace_is_trimmed_before_matching() -> None:
    assert classify_transaction("CATHAY", " \t本行自動扣繳\n", -1) is (
        TransactionKind.PAYMENT
    )


@pytest.mark.parametrize(
    ("merchant", "amount", "expected"),
    (
        ("ＣＵＢＥＡｐｐ轉帳繳款", -4061, TransactionKind.PAYMENT),
        ("ＣＵＢＥＡｐｐ轉帳繳款", 4061, TransactionKind.SPENDING),
        ("帳單分期轉出款", -30080, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("帳單分期轉出款 01/06", -30080, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("帳單分期轉出款", 30080, TransactionKind.SPENDING),
        ("帳單分期 04/12", 2774, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("帳單分期 04/12", -2774, TransactionKind.SPENDING),
        ("帳單分期利息 04/12", 125, TransactionKind.SPENDING),
        ("商店甲", 156, TransactionKind.SPENDING),
    ),
)
def test_cathay_balance_movement_rules(
    merchant: str, amount: int, expected: TransactionKind
) -> None:
    assert classify_transaction("CATHAY", merchant, amount) is expected


@pytest.mark.parametrize(
    ("merchant", "amount", "expected"),
    (
        ("帳單分期", 6226, TransactionKind.INSTALLMENT_PRINCIPAL),
        (" 帳單分期\n", 6226, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("帳單分期本金", 6226, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("帳單分期", -6226, TransactionKind.SPENDING),
        ("帳分利息", 150, TransactionKind.SPENDING),
        ("帳單分期利息", 150, TransactionKind.SPENDING),
        ("帳單分期利息 04/12", 150, TransactionKind.SPENDING),
        ("退款-某商店", -109, TransactionKind.SPENDING),
        ("商店甲", 109, TransactionKind.SPENDING),
    ),
)
def test_ctbc_balance_movement_rules(
    merchant: str, amount: int, expected: TransactionKind
) -> None:
    assert classify_transaction("CTBC", merchant, amount) is expected


@pytest.mark.parametrize(
    ("bank_code", "merchant", "amount", "expected"),
    (
        ("CTBC", "帳單分期入帳", 100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CTBC", "帳單分期01/06", 100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CTBC", "帳單分期X", 100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CTBC", "帳單分期X\nY", 100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CTBC", "帳單分期利", 100, TransactionKind.SPENDING),
        ("CTBC", "xx帳單分期", 100, TransactionKind.SPENDING),
        ("CATHAY", "繳款", -100, TransactionKind.PAYMENT),
        ("CATHAY", "帳單分期轉出款", -100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CATHAY", "帳單分期 04/12", 100, TransactionKind.INSTALLMENT_PRINCIPAL),
        ("CATHAY", "帳單分期利息 04/12", 100, TransactionKind.SPENDING),
        ("CATHAY", "a%b", -100, TransactionKind.SPENDING),
        ("CATHAY", "a_b", -100, TransactionKind.SPENDING),
    ),
)
def test_classifier_preserves_legacy_rule_edges(
    bank_code: str,
    merchant: str,
    amount: int,
    expected: TransactionKind,
) -> None:
    assert classify_transaction(bank_code, merchant, amount) is expected


def _source_violations(source: str) -> set[str]:
    violations: set[str] = set()
    if "GLOB" in source:
        violations.add("GLOB")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == "PAYMENT_ROW_RULES" for alias in node.names
        ):
            violations.add("PAYMENT_ROW_RULES")
        if isinstance(node, ast.Import) and any(
            alias.name.rsplit(".", 1)[-1] == "PAYMENT_ROW_RULES" for alias in node.names
        ):
            violations.add("PAYMENT_ROW_RULES")
    return violations


def test_architecture_guard_detects_duplicate_rule_implementations() -> None:
    violation = (
        "from ccas.shared.payment_rows import PAYMENT_ROW_RULES\n"
        'condition = merchant.op("GLOB")(pattern)\n'
    )
    assert _source_violations(violation) == {"GLOB", "PAYMENT_ROW_RULES"}


def test_classifier_rules_have_a_single_owner() -> None:
    source_root = Path(__file__).resolve().parents[3] / "src" / "ccas"
    classifier_path = source_root / "shared" / "payment_rows.py"
    violations = {
        f"{path.relative_to(source_root)}: {violation}"
        for path in source_root.rglob("*.py")
        if path != classifier_path
        for violation in _source_violations(path.read_text(encoding="utf-8"))
    }
    assert violations == set()
    assert "GLOB" not in classifier_path.read_text(encoding="utf-8")
