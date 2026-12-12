#!/usr/bin/env python3
"""Summarize unmatched_row_count vs 摘要勾稽 from parse_snapshot JSON output."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path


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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())