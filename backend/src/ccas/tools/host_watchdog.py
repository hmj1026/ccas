"""Independent host watchdog for non-Docker CCAS services.

Probes Redis, RQ worker registration, API readiness, scheduler heartbeat,
loopback MCP HTTP auth, and time since the last successful ingestion. Designed
to run outside supervisord as a one-shot command or background loop.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import redis
from rq import Worker
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ccas.config import Settings, get_settings
from ccas.messaging import send_message
from ccas.storage.atomic import atomic_write_bytes
from ccas.storage.database import get_engine
from ccas.storage.models import PipelineRun, PipelineRunStatus

CHECK_NAMES: tuple[str, ...] = (
    "redis",
    "worker",
    "api",
    "scheduler",
    "mcp-http",
    "ingestion",
)

_INGESTION_SCAN_LIMIT = 50
_HTTP_TIMEOUT_SECONDS = 5.0
_REDIS_TIMEOUT_SECONDS = 3


@dataclass(frozen=True)
class CheckResult:
    """Result of a single watchdog probe."""

    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class Report:
    """Aggregated watchdog probe report."""

    checked_at: datetime
    results: tuple[CheckResult, ...]
    last_successful_ingestion_at: datetime | None

    @property
    def failing(self) -> tuple[str, ...]:
        """Return failing check names in report order."""
        return tuple(result.name for result in self.results if not result.ok)

    @property
    def ok(self) -> bool:
        """Return True when every selected check passed."""
        return all(result.ok for result in self.results)


@dataclass(frozen=True)
class WatchdogState:
    """Persisted state machine for edge-triggered notifications."""

    state: str = "ok"
    consecutive_failures: int = 0
    failing: tuple[str, ...] = ()
    changed_at: str | None = None
    pending: str | None = None


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _hours_since(last: datetime, now: datetime) -> float:
    return max(0.0, (now - last).total_seconds() / 3600.0)


def probe_redis(redis_url: str) -> CheckResult:
    """Check whether Redis answers PING."""
    client: redis.Redis | None = None
    try:
        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_TIMEOUT_SECONDS,
        )
        ok = bool(client.ping())
    except Exception:
        return CheckResult("redis", False, "no PONG from Redis")
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    if ok:
        return CheckResult("redis", True, "PONG")
    return CheckResult("redis", False, "no PONG from Redis")


def probe_worker(redis_url: str) -> CheckResult:
    """Check whether at least one RQ worker is registered in Redis."""
    client: redis.Redis | None = None
    try:
        client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_TIMEOUT_SECONDS,
        )
        workers = Worker.all(connection=client)
        count = len(workers)
    except Exception:
        return CheckResult("worker", False, "Redis unavailable")
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    if count >= 1:
        return CheckResult("worker", True, f"{count} worker(s) registered")
    return CheckResult("worker", False, "no RQ worker registered")


def probe_api(port: int) -> CheckResult:
    """Check API readiness endpoint on loopback."""
    try:
        response = httpx.get(
            f"http://127.0.0.1:{port}/health/ready",
            timeout=_HTTP_TIMEOUT_SECONDS,
        )
    except Exception:
        return CheckResult("api", False, "no HTTP response")
    if response.status_code == 200:
        return CheckResult("api", True, "HTTP 200")
    return CheckResult("api", False, f"HTTP {response.status_code}")


def probe_mcp_http(port: int) -> CheckResult:
    """Check loopback MCP HTTP auth gate (expects HTTP 401 without Bearer)."""
    try:
        response = httpx.get(
            f"http://127.0.0.1:{port}/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            timeout=_HTTP_TIMEOUT_SECONDS,
        )
    except Exception:
        return CheckResult("mcp-http", False, "no HTTP response")
    if response.status_code == 401:
        return CheckResult("mcp-http", True, "HTTP 401")
    return CheckResult("mcp-http", False, f"HTTP {response.status_code}")


def probe_scheduler(
    heartbeat_path: Path,
    *,
    max_age_seconds: int,
    now: datetime,
) -> CheckResult:
    """Check scheduler heartbeat file existence and age."""
    try:
        stat = heartbeat_path.stat()
    except OSError:
        return CheckResult("scheduler", False, "heartbeat file missing")
    mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
    age_seconds = max(0, round((now - mtime).total_seconds()))
    if age_seconds <= max_age_seconds:
        return CheckResult("scheduler", True, f"heartbeat {age_seconds}s old")
    return CheckResult(
        "scheduler",
        False,
        f"heartbeat {age_seconds}s old (limit {max_age_seconds}s)",
    )


async def last_successful_ingestion_at(session: AsyncSession) -> datetime | None:
    """Return completion time (aware UTC) of the latest succeeded ingest run."""
    stmt = (
        select(PipelineRun)
        .where(
            PipelineRun.status == PipelineRunStatus.SUCCEEDED,
            PipelineRun.completed_at.is_not(None),
        )
        .order_by(PipelineRun.completed_at.desc())
        .limit(_INGESTION_SCAN_LIMIT)
    )
    runs = (await session.execute(stmt)).scalars().all()
    for run in runs:
        summary = run.stage_summary
        if not isinstance(summary, list):
            continue
        has_ingest = any(
            isinstance(entry, dict) and entry.get("stage") == "ingest"
            for entry in summary
        )
        if has_ingest and run.completed_at is not None:
            completed = run.completed_at
            if completed.tzinfo is None:
                return completed.replace(tzinfo=UTC)
            return completed.astimezone(UTC)
    return None


def ingestion_result(
    last: datetime | None,
    *,
    max_age_hours: float,
    now: datetime,
) -> CheckResult:
    """Evaluate staleness of the last successful ingestion run."""
    if last is None:
        return CheckResult("ingestion", True, "no successful ingestion recorded yet")
    age_hours = _hours_since(last, now)
    if age_hours <= max_age_hours:
        return CheckResult(
            "ingestion",
            True,
            f"last successful ingestion {age_hours:.1f}h ago",
        )
    return CheckResult(
        "ingestion",
        False,
        f"last successful ingestion {age_hours:.1f}h ago (limit {max_age_hours:g}h)",
    )


async def _probe_ingestion(
    settings: Settings,
    *,
    max_age_hours: float,
    now: datetime,
) -> tuple[CheckResult, datetime | None]:
    try:
        url = make_url(settings.database_url)
    except Exception:
        return CheckResult("ingestion", False, "database unavailable"), None

    if (
        url.drivername.startswith("sqlite")
        and url.database
        and url.database != ":memory:"
    ):
        if not Path(url.database).exists():
            return CheckResult("ingestion", False, "database file not found"), None

    engine: AsyncEngine | None = None
    try:
        engine = get_engine()
        async with AsyncSession(engine) as session:
            last = await last_successful_ingestion_at(session)
    except Exception:
        return CheckResult("ingestion", False, "database unavailable"), None
    finally:
        if engine is not None:
            await engine.dispose()

    return ingestion_result(last, max_age_hours=max_age_hours, now=now), last


async def collect_report(
    settings: Settings,
    *,
    checks: Sequence[str],
    heartbeat_max_age_seconds: int,
    ingestion_max_age_hours: float,
    now: datetime,
) -> Report:
    """Run all selected probes and assemble a Report."""
    results: list[CheckResult] = []
    last_ingested: datetime | None = None
    for name in checks:
        if name == "redis":
            results.append(probe_redis(settings.redis_url))
        elif name == "worker":
            results.append(probe_worker(settings.redis_url))
        elif name == "api":
            results.append(probe_api(settings.api_port))
        elif name == "scheduler":
            results.append(
                probe_scheduler(
                    settings.scheduler_heartbeat_path,
                    max_age_seconds=heartbeat_max_age_seconds,
                    now=now,
                )
            )
        elif name == "mcp-http":
            results.append(probe_mcp_http(settings.mcp_http_port))
        elif name == "ingestion":
            result, last_ingested = await _probe_ingestion(
                settings,
                max_age_hours=ingestion_max_age_hours,
                now=now,
            )
            results.append(result)
    return Report(
        checked_at=now.astimezone(UTC),
        results=tuple(results),
        last_successful_ingestion_at=last_ingested,
    )


def apply_report(
    state: WatchdogState,
    report: Report,
    *,
    fail_after: int,
) -> WatchdogState:
    """Advance the watchdog notification state machine."""
    if report.ok:
        if state.state == "failing":
            pending = None if state.pending is not None else "recovery"
            return WatchdogState(
                state="ok",
                consecutive_failures=0,
                failing=(),
                changed_at=_format_utc(report.checked_at),
                pending=pending,
            )
        return WatchdogState(
            state=state.state,
            consecutive_failures=0,
            failing=state.failing,
            changed_at=state.changed_at,
            pending=state.pending,
        )

    consecutive = state.consecutive_failures + 1
    if state.state == "ok" and consecutive >= fail_after:
        pending = None if state.pending is not None else "alert"
        return WatchdogState(
            state="failing",
            consecutive_failures=consecutive,
            failing=report.failing,
            changed_at=_format_utc(report.checked_at),
            pending=pending,
        )
    return WatchdogState(
        state=state.state,
        consecutive_failures=consecutive,
        failing=state.failing,
        changed_at=state.changed_at,
        pending=state.pending,
    )


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def load_state(path: Path) -> WatchdogState:
    """Load persisted watchdog state, falling back to ok on corruption."""
    if not path.exists():
        return WatchdogState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("state must be an object")
        state_val = raw.get("state", "ok")
        consecutive = raw.get("consecutive_failures", 0)
        failing = raw.get("failing", [])
        changed_at = raw.get("changed_at")
        pending = raw.get("pending")
        if (
            state_val not in ("ok", "failing")
            or not _is_non_negative_int(consecutive)
            or not isinstance(failing, list)
            or not all(isinstance(item, str) for item in failing)
            or (changed_at is not None and not isinstance(changed_at, str))
            or (pending is not None and pending not in ("alert", "recovery"))
        ):
            raise ValueError("invalid state fields")
    except OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError:
        print(
            "watchdog: state file is unreadable; starting from ok",
            file=sys.stderr,
        )
        return WatchdogState()
    return WatchdogState(
        state=state_val,
        consecutive_failures=consecutive,
        failing=tuple(failing),
        changed_at=changed_at,
        pending=pending,
    )


def save_state(path: Path, state: WatchdogState) -> None:
    """Persist watchdog state atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": state.state,
        "consecutive_failures": state.consecutive_failures,
        "failing": list(state.failing),
        "changed_at": state.changed_at,
        "pending": state.pending,
    }
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, data, mode=0o600)


def render_alert(report: Report) -> str:
    """Render the Traditional Chinese Telegram alert message."""
    lines = [f"[CCAS watchdog] 服務異常：{', '.join(report.failing)}"]
    for result in report.results:
        if not result.ok:
            lines.append(f"- {result.name}: {result.detail}")
    return "\n".join(lines)


def render_recovery(report: Report) -> str:
    """Render the Traditional Chinese Telegram recovery message."""
    return f"[CCAS watchdog] 服務已恢復正常（{_format_utc(report.checked_at)}）"


async def deliver_pending(
    state: WatchdogState,
    report: Report,
    settings: Settings,
    *,
    send: Callable[..., Awaitable[object]] = send_message,
) -> WatchdogState:
    """Deliver a pending alert or recovery message once."""
    if state.pending is None:
        return state
    if state.pending == "recovery" and not report.ok:
        return state
    kind = state.pending
    token = settings.telegram_bot_token.get_secret_value()
    chat_id = settings.telegram_chat_id
    if not token or not chat_id:
        print(
            f"watchdog: Telegram is not configured; {kind} not sent",
            file=sys.stderr,
        )
        return WatchdogState(
            state=state.state,
            consecutive_failures=state.consecutive_failures,
            failing=state.failing,
            changed_at=state.changed_at,
            pending=None,
        )

    text = render_alert(report) if kind == "alert" else render_recovery(report)
    try:
        await send(token, chat_id, text)
    except Exception as exc:
        print(
            f"watchdog: {kind} notification failed ({type(exc).__name__}); "
            "will retry on the next run",
            file=sys.stderr,
        )
        return state
    return WatchdogState(
        state=state.state,
        consecutive_failures=state.consecutive_failures,
        failing=state.failing,
        changed_at=state.changed_at,
        pending=None,
    )


def run_loop(
    run_once: Callable[[], int],
    *,
    interval: int,
    sleep: Callable[[float], None] = time.sleep,
    max_iterations: int | None = None,
) -> None:
    """Repeatedly run a watchdog cycle, surviving non-fatal cycle errors."""
    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        iteration += 1
        try:
            run_once()
        except Exception as exc:
            print(
                f"watchdog: cycle failed ({type(exc).__name__})",
                file=sys.stderr,
            )
        if max_iterations is None or iteration < max_iterations:
            sleep(interval)


def _format_text(report: Report) -> str:
    if report.ok:
        lines = ["ccas watchdog: ok"]
    else:
        lines = [f"ccas watchdog: FAILING ({', '.join(report.failing)})"]
    for result in report.results:
        label = "ok" if result.ok else "FAIL"
        lines.append(f"{result.name}: {label} - {result.detail}")
    if report.last_successful_ingestion_at is None:
        lines.append("last_successful_ingestion: never")
    else:
        last_ts = _format_utc(report.last_successful_ingestion_at)
        lines.append(f"last_successful_ingestion: {last_ts}")
    return "\n".join(lines)


def _format_json(report: Report) -> str:
    last = report.last_successful_ingestion_at
    payload = {
        "status": "ok" if report.ok else "failing",
        "checked_at": _format_utc(report.checked_at),
        "failing": list(report.failing),
        "checks": [asdict(result) for result in report.results],
        "last_successful_ingestion_at": _format_utc(last) if last is not None else None,
        "hours_since_last_successful_ingestion": (
            round(_hours_since(last, report.checked_at), 1)
            if last is not None
            else None
        ),
    }
    return json.dumps(payload, ensure_ascii=False)


def _parse_checks(value: str) -> tuple[str, ...]:
    names = tuple(part.strip() for part in value.split(",") if part.strip())
    if not names:
        raise argparse.ArgumentTypeError("at least one check name is required")
    for name in names:
        if name not in CHECK_NAMES:
            raise argparse.ArgumentTypeError(
                f"unknown check {name!r}; expected one of: {', '.join(CHECK_NAMES)}"
            )
    return names


def _positive_int(minimum: int) -> Callable[[str], int]:
    def _parse(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be an integer") from exc
        if parsed < minimum:
            raise argparse.ArgumentTypeError(f"must be >= {minimum}")
        return parsed

    return _parse


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return parsed


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--checks",
        type=_parse_checks,
        default=CHECK_NAMES,
        help="Comma-separated check names (default: all checks).",
    )
    parser.add_argument(
        "--heartbeat-max-age",
        type=_positive_int(1),
        default=120,
        help="Max scheduler heartbeat age in seconds (default: 120).",
    )
    parser.add_argument(
        "--ingestion-max-age-hours",
        type=_positive_float,
        default=36.0,
        help="Max hours since last successful ingestion (default: 36).",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ccas.tools.host_watchdog",
        description="Probe CCAS host services and optionally notify via Telegram.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser(
        "check",
        help="Probe services without reading/writing state or notifying.",
    )
    _add_common_args(check_parser)
    check_parser.add_argument(
        "--json",
        action="store_true",
        help="Print a single JSON report line to stdout.",
    )

    notify_parser = subparsers.add_parser(
        "notify",
        help="Probe once and send one Telegram message per state change.",
    )
    _add_common_args(notify_parser)
    notify_parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Override watchdog state file path.",
    )
    notify_parser.add_argument(
        "--fail-after",
        type=_positive_int(1),
        default=2,
        help="Consecutive failing runs before alerting (default: 2).",
    )

    loop_parser = subparsers.add_parser(
        "loop",
        help="Run notify continuously at a fixed interval.",
    )
    _add_common_args(loop_parser)
    loop_parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Override watchdog state file path.",
    )
    loop_parser.add_argument(
        "--fail-after",
        type=_positive_int(1),
        default=2,
        help="Consecutive failing runs before alerting (default: 2).",
    )
    loop_parser.add_argument(
        "--interval",
        type=_positive_int(10),
        default=60,
        help="Seconds between probe cycles (default: 60).",
    )
    loop_parser.add_argument(
        "--pid-file",
        type=Path,
        default=None,
        help="Write this process PID atomically after acquiring the loop lock.",
    )
    return parser


def _default_state_file(settings: Settings) -> Path:
    return settings.scheduler_heartbeat_path.parent / "watchdog-state.json"


def _write_pid_file(pid_file: Path, pid: int) -> None:
    atomic_write_bytes(pid_file, f"{pid}\n".encode("ascii"), mode=0o600)


def _remove_own_pid_file(pid_file: Path, pid: int) -> None:
    try:
        current = pid_file.read_text(encoding="ascii").strip()
    except OSError:
        return
    if current == str(pid):
        try:
            pid_file.unlink()
        except OSError:
            pass


def _handle_sigterm(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


class _LoopAlreadyRunningError(RuntimeError):
    """Raised when another watchdog loop holds the state lock file."""


@contextmanager
def _acquire_loop_lock(state_file: Path) -> Iterator[None]:
    """Hold an exclusive non-blocking flock beside the state file."""
    lock_path = state_file.with_name(f"{state_file.name}.lock")
    fd: int | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        print(
            f"watchdog: cannot open lock file ({type(exc).__name__})",
            file=sys.stderr,
        )
        yield
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _LoopAlreadyRunningError("watchdog loop is already running") from None
        yield
    finally:
        os.close(fd)


async def _run_notify_cycle(
    settings: Settings,
    *,
    checks: Sequence[str],
    heartbeat_max_age_seconds: int,
    ingestion_max_age_hours: float,
    state_file: Path,
    fail_after: int,
    state_override: WatchdogState | None = None,
    swallow_save_error: bool = False,
) -> tuple[Report, WatchdogState, bool]:
    report = await collect_report(
        settings,
        checks=checks,
        heartbeat_max_age_seconds=heartbeat_max_age_seconds,
        ingestion_max_age_hours=ingestion_max_age_hours,
        now=datetime.now(UTC),
    )
    state = state_override if state_override is not None else load_state(state_file)
    state = apply_report(state, report, fail_after=fail_after)
    state = await deliver_pending(state, report, settings, send=send_message)
    try:
        save_state(state_file, state)
    except Exception as exc:
        if not swallow_save_error:
            raise
        print(
            f"watchdog: failed to save state ({type(exc).__name__})",
            file=sys.stderr,
        )
        return report, state, False
    return report, state, True


async def _run_notify(
    settings: Settings,
    *,
    checks: Sequence[str],
    heartbeat_max_age_seconds: int,
    ingestion_max_age_hours: float,
    state_file: Path,
    fail_after: int,
) -> Report:
    report, _, _ = await _run_notify_cycle(
        settings,
        checks=checks,
        heartbeat_max_age_seconds=heartbeat_max_age_seconds,
        ingestion_max_age_hours=ingestion_max_age_hours,
        state_file=state_file,
        fail_after=fail_after,
    )
    return report


def _load_settings_or_error() -> Settings | None:
    try:
        return get_settings()
    except Exception as exc:
        print(
            f"ccas watchdog: cannot load settings ({type(exc).__name__})",
            file=sys.stderr,
        )
        return None


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for host_watchdog."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        settings = _load_settings_or_error()
        if settings is None:
            return 1
        report = asyncio.run(
            collect_report(
                settings,
                checks=args.checks,
                heartbeat_max_age_seconds=args.heartbeat_max_age,
                ingestion_max_age_hours=args.ingestion_max_age_hours,
                now=datetime.now(UTC),
            )
        )
        print(_format_json(report) if args.json else _format_text(report))
        return 0 if report.ok else 1

    if args.command == "notify":
        settings = _load_settings_or_error()
        if settings is None:
            return 1
        state_file = args.state_file or _default_state_file(settings)
        report = asyncio.run(
            _run_notify(
                settings,
                checks=args.checks,
                heartbeat_max_age_seconds=args.heartbeat_max_age,
                ingestion_max_age_hours=args.ingestion_max_age_hours,
                state_file=state_file,
                fail_after=args.fail_after,
            )
        )
        print(_format_text(report))
        return 0 if report.ok else 1

    initial_settings = _load_settings_or_error()
    if initial_settings is None:
        return 1
    loop_state_file = args.state_file or _default_state_file(initial_settings)
    in_memory_state: WatchdogState | None = None
    last_failing: frozenset[str] | None = None

    def _cycle() -> int:
        nonlocal in_memory_state, last_failing
        settings = _load_settings_or_error()
        if settings is None:
            return 1
        state_file = args.state_file or _default_state_file(settings)
        report, next_state, saved = asyncio.run(
            _run_notify_cycle(
                settings,
                checks=args.checks,
                heartbeat_max_age_seconds=args.heartbeat_max_age,
                ingestion_max_age_hours=args.ingestion_max_age_hours,
                state_file=state_file,
                fail_after=args.fail_after,
                state_override=in_memory_state,
                swallow_save_error=True,
            )
        )
        in_memory_state = None if saved else next_state
        current_failing = frozenset(report.failing)
        if last_failing is None or current_failing != last_failing:
            print(_format_text(report), flush=True)
            last_failing = current_failing
        return 0 if report.ok else 1

    try:
        with _acquire_loop_lock(loop_state_file):
            own_pid = os.getpid()
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            try:
                if args.pid_file is not None:
                    _write_pid_file(args.pid_file, own_pid)
                run_loop(_cycle, interval=args.interval)
            finally:
                signal.signal(signal.SIGTERM, prev_sigterm)
                if args.pid_file is not None:
                    _remove_own_pid_file(args.pid_file, own_pid)
    except _LoopAlreadyRunningError:
        print("watchdog: loop is already running", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
