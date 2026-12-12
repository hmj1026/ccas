"""Quality findings for deliberately skipped foreign-currency transaction rows."""

from __future__ import annotations

from ccas.parser.result import ParseResult, QualityFinding

_SKIPPED_FOREIGN_TXN_ADVISORY = (
    "{bank_code} 帳單含 {count} 筆外幣交易明細，但未擷取到外幣應繳餘額"
)


def quality_findings_for_skipped_foreign_txn_lines(
    result: ParseResult,
) -> tuple[QualityFinding, ...]:
    count = result.skipped_foreign_txn_count
    if count <= 0 or result.foreign_balances:
        return ()
    return (
        QualityFinding(
            _SKIPPED_FOREIGN_TXN_ADVISORY.format(
                bank_code=result.bank_code,
                count=count,
            ),
            blocking=False,
        ),
    )


class SkippedForeignTxnQualityMixin:
    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        return quality_findings_for_skipped_foreign_txn_lines(result)
