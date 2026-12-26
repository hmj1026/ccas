r"""Snapshot rules-parser output over local statement PDFs and compare two snapshots.

A parser change is checked against real statements by snapshotting before and
after and reading the difference. Snapshots hold statement contents, so they are
written outside the repository and never committed.

Usage, from the checkout whose parsers should run:

    cd backend
    uv run python ../scripts/parse_snapshot.py run --out /path/outside/repo/base
    # switch to the changed code, then
    uv run python ../scripts/parse_snapshot.py run --out /path/outside/repo/new
    python3 ../scripts/parse_snapshot.py diff /path/outside/repo/base \
        /path/outside/repo/new

`run` writes OUT/<BANK>/<pdf-stem>.json for every PDF under STAGING/<BANK>/ and
OUT/_summary.json. `diff` prints one line per distinct (bank, field, old, new)
change with the number of files it occurs in. It exits 0 when the snapshots are
equal and 1 when anything differs. Both commands exit 2 when they cannot give an
answer: unusable paths, an unreadable snapshot, or a bank whose every PDF failed.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import json
import sys
import traceback
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SUMMARY_NAME = "_summary.json"
VALUE_WIDTH = 120
ABSENT = "(absent)"

Snapshot = tuple[str, str, dict[str, Any]]


def _default(obj: object) -> object:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = dataclasses.asdict(obj)
        if "findings" in data and hasattr(obj, "review_reasons"):
            # Keep the snapshot shape: findings are recorded as their text.
            del data["findings"]
            data["review_reasons"] = list(getattr(obj, "review_reasons"))
        return data
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    return repr(obj)


def _plain(value: object) -> Any:
    return json.loads(json.dumps(value, default=_default))


def _error(exc: BaseException) -> dict[str, str]:
    return {"error_type": type(exc).__name__, "error": str(exc)}


def _snapshot_one(job: tuple[str, str]) -> Snapshot:
    """Parse one PDF with every registered parser of its bank.

    A parser failure is part of the snapshot: it is recorded under the candidate
    so that a change which starts or stops failing shows up in the diff.
    """
    bank, pdf = job
    import ccas.parser.banks  # noqa: F401  (registers parsers)
    from ccas.parser.candidate_gate import (
        Accepted,
        Rejected,
        ZeroBalance,
        evaluate_rules_candidate,
    )
    from ccas.parser.pages import open_statement_pages
    from ccas.parser.registry import registry

    path = Path(pdf)
    record: dict[str, Any] = {"bank": bank, "file": path.name, "candidates": []}
    try:
        candidates = registry.resolve(bank)
    except Exception as exc:  # noqa: BLE001 - recorded in the snapshot
        record["resolve"] = _error(exc)
        return bank, path.stem, record

    for parser in candidates:
        entry: dict[str, Any] = {"version": parser.version}
        try:
            with open_statement_pages(path) as pages:
                attempt = evaluate_rules_candidate(
                    parser, pages, pdf_filename=path.name
                )
            entry["can_parse"] = (
                _error(attempt.can_parse)
                if isinstance(attempt.can_parse, Exception)
                else attempt.can_parse
            )
            verdict = attempt.verdict
        except Exception as exc:  # noqa: BLE001 - recorded in the snapshot
            entry["can_parse"] = _error(exc)
            entry["parse"] = _error(exc)
            entry["trace_tail"] = traceback.format_exc().splitlines()[-1]
            record["candidates"].append(entry)
            continue
        if isinstance(verdict, Accepted):
            entry["verdict"] = verdict.__class__.__name__
            entry["result"] = _plain(verdict.candidate)
        elif isinstance(verdict, Rejected):
            entry["verdict"] = verdict.__class__.__name__
            entry["reason"] = verdict.reason
            if verdict.candidate is not None:
                entry["result"] = _plain(verdict.candidate)
        elif isinstance(verdict, ZeroBalance):
            entry["verdict"] = verdict.__class__.__name__
            entry["reason"] = verdict.reason
        else:
            entry["parse"] = _error(RuntimeError(f"unknown verdict {verdict!r}"))
        record["candidates"].append(entry)
    return bank, path.stem, record


def _write_json(target: Path, value: object) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1),
        encoding="utf-8",
    )


def run(
    staging: Path,
    out: Path,
    jobs: int,
    snapshot: Callable[[tuple[str, str]], Snapshot] = _snapshot_one,
) -> int:
    if out.resolve().is_relative_to(ROOT):
        print(
            f"refusing --out {out}: snapshots hold statement contents and must be "
            "written outside the repository",
            file=sys.stderr,
        )
        return 2
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        print(
            f"refusing --out {out}: it is not empty, and files from an earlier run "
            "would be compared as part of this one",
            file=sys.stderr,
        )
        return 2
    if jobs < 1:
        print(f"--jobs must be at least 1, got {jobs}", file=sys.stderr)
        return 2
    if not staging.is_dir():
        print(f"staging directory not found: {staging}", file=sys.stderr)
        return 2
    work = [
        (bank_dir.name, str(pdf))
        for bank_dir in sorted(p for p in staging.iterdir() if p.is_dir())
        for pdf in sorted(bank_dir.glob("*.pdf"))
    ]
    if not work:
        print(f"no PDFs under {staging}/<BANK>/", file=sys.stderr)
        return 2

    summary: dict[str, dict[str, int]] = {}

    def collect(results: Iterable[Snapshot]) -> None:
        for bank, stem, record in results:
            _write_json(out / bank / f"{stem}.json", record)
            bucket = summary.setdefault(bank, {"pdfs": 0, "parsed": 0, "failed": 0})
            bucket["pdfs"] += 1
            parsed = any("result" in entry for entry in record["candidates"])
            bucket["parsed" if parsed else "failed"] += 1

    if jobs == 1:
        collect(map(snapshot, work))
    else:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            collect(pool.map(snapshot, work, chunksize=4))

    _write_json(out / SUMMARY_NAME, summary)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    # A bank that parses nothing usually means a broken environment. Two such
    # snapshots would compare as equal, so this must not look like success.
    broken = [bank for bank, n in sorted(summary.items()) if n["failed"] == n["pdfs"]]
    for bank in broken:
        print(
            f"{bank}: all {summary[bank]['pdfs']} PDFs failed to parse", file=sys.stderr
        )
    return 2 if broken else 0


def _without_keys(value: Any, ignored: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_keys(item, ignored)
            for key, item in value.items()
            if key not in ignored
        }
    if isinstance(value, list):
        return [_without_keys(item, ignored) for item in value]
    return value


def _flatten(value: Any, prefix: str = "") -> dict[str, str]:
    """Map each leaf's path to its JSON text.

    A list of scalars and an empty object each count as one leaf. Values are
    kept as JSON text so that `false` and `0`, or `1` and `1.0`, stay distinct.
    Paths join keys with "."; a key that itself contains "." or "[" could collide
    with a nested path, which parser field names never do.
    """
    if isinstance(value, dict) and value:
        flat: dict[str, str] = {}
        for key, item in value.items():
            flat.update(_flatten(item, f"{prefix}.{key}" if prefix else key))
        return flat
    nested = isinstance(value, list) and any(
        isinstance(item, (dict, list)) for item in value
    )
    if nested:
        flat = {}
        for index, item in enumerate(value):
            flat.update(_flatten(item, f"{prefix}[{index}]"))
        return flat
    return {prefix: json.dumps(value, ensure_ascii=False, sort_keys=True)}


def _snapshot_files(root: Path) -> dict[str, Path]:
    return {
        path.relative_to(root).as_posix(): path
        for path in root.rglob("*.json")
        if path.name != SUMMARY_NAME
    }


def _load(path: Path, ignored: frozenset[str]) -> dict[str, str]:
    return _flatten(_without_keys(json.loads(path.read_text("utf-8")), ignored))


def _shown(text: str) -> str:
    return text if len(text) <= VALUE_WIDTH else text[: VALUE_WIDTH - 1] + "…"


def diff(base: Path, new: Path, ignored: frozenset[str]) -> int:
    base_files, new_files = _snapshot_files(base), _snapshot_files(new)
    for label, root, files in (("base", base, base_files), ("new", new, new_files)):
        if not files:
            print(f"no snapshot files under {label} directory {root}", file=sys.stderr)
            return 2

    only_base = sorted(base_files.keys() - new_files.keys())
    only_new = sorted(new_files.keys() - base_files.keys())
    common = sorted(base_files.keys() & new_files.keys())

    changes: collections.Counter[tuple[str, str, str, str]] = collections.Counter()
    example: dict[tuple[str, str, str, str], str] = {}
    differing = 0
    for name in common:
        try:
            old = _load(base_files[name], ignored)
            cur = _load(new_files[name], ignored)
        except ValueError as exc:
            print(f"cannot read snapshot {name}: {exc}", file=sys.stderr)
            return 2
        changed = False
        for field in sorted(old.keys() | cur.keys()):
            before, after = old.get(field, ABSENT), cur.get(field, ABSENT)
            if before == after:
                continue
            changed = True
            key = (name.split("/", 1)[0], field, before, after)
            changes[key] += 1
            example.setdefault(key, name)
        differing += changed

    for name in only_base:
        print(f"only in base: {name}")
    for name in only_new:
        print(f"only in new: {name}")
    for key, count in sorted(changes.items()):
        bank, field, before, after = key
        print(
            f"{count} {bank} {field} {_shown(before)} -> {_shown(after)}"
            f" | e.g. {example[key]}"
        )
    print(f"{differing} of {len(common)} files differ")
    return 1 if differing or only_base or only_new else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    run_parser = commands.add_parser("run", help="snapshot parser output")
    run_parser.add_argument(
        "--staging",
        type=Path,
        default=ROOT / "backend/data/staging",
        help="directory with one sub-directory of PDFs per bank code",
    )
    run_parser.add_argument("--out", type=Path, required=True)
    run_parser.add_argument("--jobs", type=int, default=8)

    diff_parser = commands.add_parser("diff", help="compare two snapshots")
    diff_parser.add_argument("base", type=Path)
    diff_parser.add_argument("new", type=Path)
    diff_parser.add_argument(
        "--ignore-key",
        action="append",
        default=[],
        help="drop this key and everything under it, at any depth; repeatable",
    )

    args = parser.parse_args(argv)
    if args.command == "run":
        return run(args.staging, args.out, args.jobs)
    return diff(args.base, args.new, frozenset(args.ignore_key))


if __name__ == "__main__":
    raise SystemExit(main())
