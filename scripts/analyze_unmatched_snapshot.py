#!/usr/bin/env python3
"""Summarize unmatched_row_count vs 摘要勾稽 from parse_snapshot JSON output."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend" / "src"))

from ccas.parser.result import (  # noqa: E402
    ForeignCurrencyBalance,
    ParseResult,
    StatementBalance,
    TransactionItem,
    quality_findings_for_unmatched_rows,
)


def _summary_balance_ok(candidate: dict) -> bool | None:
    result = candidate.get("result") or {}
    assessment = candidate.get("assessment") or {}
    reasons = list(result.get("review_reasons") or []) + list(
        assessment.get("review_reasons") or []
    )
    if any("摘要勾稽不符" in reason for reason in reasons):
        return False
    if result.get("statement_balance") is None:
        if any("未執行摘要勾稽" in reason for reason in reasons):
            return None
        return None
    if float(assessment.get("check_score", 0)) >= 1.0:
        return True
    if any("讀不到帳單摘要" in reason for reason in reasons):
        return None
    return False


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <snapshot-out-dir>", file=sys.stderr)
        return 2
    snap_root = Path(sys.argv[1])
    by_bank: dict[str, dict[str, int]] = defaultdict(
        lambda: {"pass": 0, "fail": 0, "unknown": 0}
    )
    needs_review: Counter[str] = Counter()
    nonzero_total: Counter[str] = Counter()

    for bank_dir in sorted(path for path in snap_root.iterdir() if path.is_dir()):
        bank = bank_dir.name
        for json_path in bank_dir.glob("*.json"):
            candidate = json.loads(json_path.read_text()).get("candidates", [{}])[0]
            count = (candidate.get("result") or {}).get("unmatched_row_count")
            if count is None or count <= 0:
                continue
            nonzero_total[bank] += 1
            ok = _summary_balance_ok(candidate)
            if ok is True:
                by_bank[bank]["pass"] += 1
            elif ok is False:
                by_bank[bank]["fail"] += 1
            else:
                by_bank[bank]["unknown"] += 1
            needs_review[bank] += 1

    print("count>0 by bank and 摘要勾稽:")
    for bank in sorted(nonzero_total):
        bucket = by_bank[bank]
        print(
            f"  {bank}: total={nonzero_total[bank]} "
            f"pass={bucket['pass']} fail={bucket['fail']} unknown={bucket['unknown']}"
        )
    print("needs_review if advisory on count>0:")
    for bank, n in sorted(needs_review.items()):
        print(f"  {bank}: {n}")

    finding_counts: Counter[str] = Counter()
    for bank_dir in sorted(path for path in snap_root.iterdir() if path.is_dir()):
        bank = bank_dir.name
        for json_path in bank_dir.glob("*.json"):
            raw = json.loads(json_path.read_text())
            result = (raw.get("candidates") or [{}])[0].get("result") or {}
            count = result.get("unmatched_row_count")
            if count is None or count <= 0:
                continue
            balance = result.get("statement_balance")
            stmt_balance = None
            if balance is not None:
                stmt_balance = StatementBalance(
                    carried_balance=int(balance["carried_balance"]),
                    new_charges=balance.get("new_charges"),
                    other_charges=int(balance.get("other_charges", 0)),
                    payments_received=balance.get("payments_received"),
                )
            txs = tuple(
                TransactionItem(
                    trans_date=date.fromisoformat(item["trans_date"]),
                    merchant=item["merchant"],
                    amount=int(item["amount"]),
                    posting_date=(
                        date.fromisoformat(item["posting_date"])
                        if item.get("posting_date")
                        else None
                    ),
                    card_last4=item.get("card_last4"),
                )
                for item in result.get("transactions") or ()
            )
            foreign = tuple(
                ForeignCurrencyBalance(
                    currency=row["currency"],
                    total_amount=row["total_amount"],
                )
                for row in result.get("foreign_balances") or ()
            )
            parse_result = ParseResult(
                bank_code=result.get("bank_code", bank),
                billing_month=result["billing_month"],
                total_amount=int(result["total_amount"]),
                due_date=date.fromisoformat(result["due_date"]),
                statement_balance=stmt_balance,
                foreign_balances=foreign,
                transactions=txs,
                unmatched_row_count=int(count),
            )
            if quality_findings_for_unmatched_rows(parse_result):
                finding_counts[bank] += 1
    print("unmatched advisory finding after balance gate:")
    for bank, n in sorted(finding_counts.items()):
        print(f"  {bank}: {n}")
    if not finding_counts:
        print("  (none)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
