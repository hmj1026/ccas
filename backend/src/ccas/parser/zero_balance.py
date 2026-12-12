"""零結帳單（Zero-balance statement）判定 — GLOSSARY 規則的單一實作。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ccas.errors import CcasError, _fmt
from ccas.parser.result import ParseResult


class ZeroBalanceStatement(CcasError):  # noqa: N818
    """Parser 判定附件為零結帳單；由 candidate gate 轉成略過 verdict。"""

    def __init__(
        self, description: str = "zero-balance historical bill", reason: str = "", **ctx
    ) -> None:
        super().__init__(_fmt("Parse", description, reason), context=ctx)


@dataclass(frozen=True)
class ZeroBalanceEvidence:
    """各銀行提供的零結帳單證據；共用規則在此判定是否為零結帳單。"""

    currency_amounts_due: tuple[tuple[str, int], ...]
    transaction_count: int
    skipped_foreign_consumer_count: int = 0
    all_currency_amounts_due_established: bool = True
    zero_balance_marker_present: bool = False


def is_zero_balance_statement(evidence: ZeroBalanceEvidence) -> bool:
    if not evidence.currency_amounts_due:
        return False
    if any(amount != 0 for _, amount in evidence.currency_amounts_due):
        return False
    if evidence.transaction_count != 0:
        return False
    if evidence.skipped_foreign_consumer_count != 0:
        return False
    if not evidence.all_currency_amounts_due_established:
        if not evidence.zero_balance_marker_present:
            return False
    return True


def raise_if_zero_balance_statement(
    evidence: ZeroBalanceEvidence,
    *,
    skip_reason: str,
) -> None:
    if is_zero_balance_statement(evidence):
        raise ZeroBalanceStatement("zero-balance historical bill", reason=skip_reason)


def evidence_from_parse_result(
    result: ParseResult,
    *,
    currency_amounts_due: Sequence[tuple[str, int]] | None = None,
) -> ZeroBalanceEvidence:
    if currency_amounts_due is None:
        amounts: list[tuple[str, int]] = [("TWD", result.total_amount)]
        for balance in result.foreign_balances:
            amounts.append((balance.currency, int(balance.total_amount)))
        currency_amounts_due = amounts
    return ZeroBalanceEvidence(
        currency_amounts_due=tuple(currency_amounts_due),
        transaction_count=len(result.transactions),
        skipped_foreign_consumer_count=result.skipped_foreign_txn_count,
        all_currency_amounts_due_established=True,
    )


def enforce_zero_balance_outcome(
    result: ParseResult,
    *,
    skip_reason: str,
    currency_amounts_due: Sequence[tuple[str, int]] | None = None,
) -> ParseResult:
    raise_if_zero_balance_statement(
        evidence_from_parse_result(result, currency_amounts_due=currency_amounts_due),
        skip_reason=skip_reason,
    )
    return result
