import asyncio
import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ccas.storage.models import Base, PipelineRun
from ccas.tools import host_watchdog as wd
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS, wait_until

NOW = datetime.now(UTC).replace(microsecond=0)
BAD = wd.Report(NOW, (wd.CheckResult("redis", False, "no PONG from Redis"),), None)
GOOD = wd.Report(NOW, (wd.CheckResult("redis", True, "PONG"),), None)
ALERT = wd.apply_report(wd.WatchdogState(), BAD, fail_after=1)
SENT = replace(ALERT, pending=None)


@pytest.fixture
def settings(monkeypatch, tmp_path):
    config = build_test_settings(
        telegram_bot_token="token",
        telegram_chat_id="123",
        scheduler_heartbeat_path=tmp_path / "heartbeat",
        database_url=f"sqlite+aiosqlite:///{tmp_path}/db",
    )
    monkeypatch.setattr(wd, "get_settings", lambda: config)
    return config


def test_alert_is_queued_once_after_fail_after_consecutive_failures():
    first = wd.apply_report(wd.WatchdogState(), BAD, fail_after=2)
    assert first.pending is None and first.state == "ok"
    second = wd.apply_report(first, BAD, fail_after=2)
    assert second.state == "failing" and second.pending == "alert"


def test_no_second_alert_while_still_failing():
    state = SENT
    for report in (
        BAD,
        replace(BAD, results=(wd.CheckResult("api", False, "HTTP 503"),)),
        BAD,
    ):
        state = wd.apply_report(state, report, fail_after=2)
        assert state.pending is None and state.state == "failing"


def test_recovery_is_queued_once_when_checks_pass_again():
    state = wd.apply_report(SENT, GOOD, fail_after=2)
    assert state.state == "ok" and state.pending == "recovery"
    assert (
        wd.apply_report(replace(state, pending=None), GOOD, fail_after=2).pending
        is None
    )


def test_single_failure_below_fail_after_sends_nothing():
    state = wd.WatchdogState()
    for report in (BAD, GOOD):
        state = wd.apply_report(state, report, fail_after=2)
        assert state.pending is None and state.state == "ok"
    assert state.consecutive_failures == 0


def test_unsent_alert_and_recovery_cancel_out():
    assert ALERT.pending == "alert"
    assert wd.apply_report(ALERT, GOOD, fail_after=1).pending is None


def test_unsent_recovery_and_new_alert_cancel_out():
    recovery_state = wd.apply_report(SENT, GOOD, fail_after=2)
    assert recovery_state.state == "ok" and recovery_state.pending == "recovery"
    one_failure = wd.apply_report(recovery_state, BAD, fail_after=2)
    assert one_failure.state == "ok" and one_failure.pending == "recovery"
    second_failure = wd.apply_report(one_failure, BAD, fail_after=2)
    assert second_failure.state == "failing" and second_failure.pending is None


async def test_deliver_pending_sends_once_and_clears(settings):
    send = AsyncMock()
    state = await wd.deliver_pending(ALERT, BAD, settings, send=send)
    assert state.pending is None
    send.assert_awaited_once_with(
        "token", "123", "[CCAS watchdog] 服務異常：redis\n- redis: no PONG from Redis"
    )


async def test_deliver_pending_keeps_pending_when_send_raises(settings, capsys):
    state = await wd.deliver_pending(
        ALERT, BAD, settings, send=AsyncMock(side_effect=RuntimeError("boom-secret"))
    )
    assert state.pending == "alert"
    err = capsys.readouterr().err
    assert "will retry on the next run" in err and "boom-secret" not in err


async def test_deliver_pending_without_telegram_logs_and_drops(capsys):
    send = AsyncMock()
    state = await wd.deliver_pending(
        ALERT, BAD, build_test_settings(telegram_chat_id="123"), send=send
    )
    send.assert_not_called()
    assert (
        state.pending is None
        and "Telegram is not configured" in capsys.readouterr().err
    )


def test_notify_cli_sends_exactly_one_alert_then_one_recovery(
    settings, monkeypatch, tmp_path
):
    send = AsyncMock()
    monkeypatch.setattr(wd, "send_message", send)
    monkeypatch.setattr(
        wd,
        "probe_redis",
        Mock(side_effect=[BAD.results[0]] * 4 + [GOOD.results[0]] * 3),
    )
    path = tmp_path / "state"
    assert [
        wd.main(
            [
                "notify",
                "--state-file",
                str(path),
                "--fail-after",
                "2",
                "--checks",
                "redis",
            ]
        )
        for _ in range(7)
    ] == [1, 1, 1, 1, 0, 0, 0]
    assert send.await_count == 2
    assert "服務異常" in send.await_args_list[0].args[2]
    assert "服務已恢復正常" in send.await_args_list[1].args[2]
    assert path.stat().st_mode & 0o777 == 0o600


def test_check_cli_exit_codes_and_json_shape(settings, monkeypatch, capsys, tmp_path):
    for report in (GOOD, BAD):
        monkeypatch.setattr(wd, "probe_redis", Mock(return_value=report.results[0]))
        assert wd.main(["check", "--checks", "redis", "--json"]) == int(not report.ok)
        data = json.loads(capsys.readouterr().out)
        assert set(data) == {
            "status",
            "checked_at",
            "failing",
            "checks",
            "last_successful_ingestion_at",
            "hours_since_last_successful_ingestion",
        }
        assert data["failing"] == list(report.failing)
        assert data["checks"][0]["ok"] == report.ok
    assert not (tmp_path / "watchdog-state.json").exists()


async def seed(engine):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as session:
        for hours, status, stage in [
            (10, "succeeded", "ingest"),
            (2, "failed", "ingest"),
            (1, "succeeded", "parse"),
        ]:
            session.add(
                PipelineRun(
                    id=str(hours),
                    job_id=str(hours),
                    triggered_by="cli",
                    status=status,
                    completed_at=(NOW - timedelta(hours=hours)).replace(tzinfo=None),
                    stage_summary=[{"stage": stage}],
                )
            )
        await session.commit()
    await engine.dispose()


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


def test_check_reports_time_since_last_successful_ingestion(
    settings, monkeypatch, capsys
):
    engine = create_async_engine(settings.database_url)
    asyncio.run(seed(engine))
    monkeypatch.setattr(wd, "get_engine", lambda: engine)
    # NOW is set at import; a slow suite gets here minutes later.
    monkeypatch.setattr(wd, "datetime", _FrozenDatetime)
    args = ["check", "--checks", "ingestion"]
    assert wd.main(args) == 0
    stamp = (NOW - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    assert f"last_successful_ingestion: {stamp}" in capsys.readouterr().out
    assert wd.main([*args, "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["hours_since_last_successful_ingestion"]
        == 10.0
    )


async def test_last_successful_ingestion_ignores_failed_and_non_ingest_runs(settings):
    engine = create_async_engine(settings.database_url)
    await seed(engine)
    async with AsyncSession(engine) as session:
        assert await wd.last_successful_ingestion_at(session) == NOW - timedelta(
            hours=10
        )
    await engine.dispose()


def test_ingestion_result_fails_when_older_than_limit():
    assert wd.ingestion_result(
        NOW - timedelta(hours=40), max_age_hours=36, now=NOW
    ) == wd.CheckResult(
        "ingestion", False, "last successful ingestion 40.0h ago (limit 36h)"
    )


def test_ingestion_result_is_ok_when_never_ingested():
    assert wd.ingestion_result(None, max_age_hours=36, now=NOW) == wd.CheckResult(
        "ingestion", True, "no successful ingestion recorded yet"
    )


async def test_missing_database_file_fails_without_creating_it(
    settings, tmp_path, monkeypatch
):
    engine = Mock()
    monkeypatch.setattr(wd, "get_engine", engine)
    report = await wd.collect_report(
        settings,
        checks=["ingestion"],
        heartbeat_max_age_seconds=120,
        ingestion_max_age_hours=36,
        now=NOW,
    )
    assert report.results == (
        wd.CheckResult("ingestion", False, "database file not found"),
    )
    engine.assert_not_called()
    assert not (tmp_path / "db").exists()


def test_probe_scheduler_reports_missing_and_stale_heartbeat(tmp_path):
    path = tmp_path / "heartbeat"
    assert wd.probe_scheduler(path, max_age_seconds=120, now=NOW) == wd.CheckResult(
        "scheduler", False, "heartbeat file missing"
    )
    path.touch()
    os.utime(path, (NOW.timestamp(), NOW.timestamp() - 300))
    assert wd.probe_scheduler(path, max_age_seconds=120, now=NOW) == wd.CheckResult(
        "scheduler", False, "heartbeat 300s old (limit 120s)"
    )


def test_probe_failures_never_expose_exception_text(monkeypatch):
    fail = Mock(side_effect=RuntimeError("secret-url"))
    monkeypatch.setattr("httpx.get", fail)
    monkeypatch.setattr("redis.Redis.from_url", fail)
    assert wd.probe_redis("secret-url").detail == "no PONG from Redis"
    assert wd.probe_worker("secret-url").detail == "Redis unavailable"
    assert (
        wd.probe_api(8000).detail
        == wd.probe_mcp_http(8001).detail
        == "no HTTP response"
    )


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"consecutive_failures":true}', '{"failing":[42]}']
)
def test_corrupt_state_file_starts_from_ok(tmp_path, capsys, content):
    path = tmp_path / "state"
    path.write_text(content)
    assert wd.load_state(path) == wd.WatchdogState()
    assert "state file is unreadable" in capsys.readouterr().err


def test_unknown_check_name_is_a_usage_error():
    with pytest.raises(SystemExit) as error:
        wd.main(["check", "--checks", "redis,nope"])
    assert error.value.code == 2


def test_run_loop_continues_after_a_failed_cycle(capsys):
    run = Mock(side_effect=[RuntimeError("secret"), 0])
    wd.run_loop(run, interval=10, sleep=Mock(), max_iterations=2)
    assert run.call_count == 2
    assert "cycle failed (RuntimeError)" in capsys.readouterr().err


async def test_pending_recovery_not_sent_while_report_is_failing(settings):
    recovery_state = wd.apply_report(SENT, GOOD, fail_after=2)
    assert recovery_state.pending == "recovery"
    failed_send = AsyncMock(side_effect=RuntimeError("transient"))
    after_fail = await wd.deliver_pending(
        recovery_state, GOOD, settings, send=failed_send
    )
    assert after_fail.pending == "recovery"

    still_bad_state = wd.apply_report(after_fail, BAD, fail_after=2)
    assert still_bad_state.state == "ok" and still_bad_state.pending == "recovery"
    send_while_bad = AsyncMock()
    kept = await wd.deliver_pending(still_bad_state, BAD, settings, send=send_while_bad)
    send_while_bad.assert_not_called()
    assert kept.pending == "recovery"

    healthy_again = wd.apply_report(kept, GOOD, fail_after=2)
    send_on_recovery = AsyncMock()
    cleared = await wd.deliver_pending(
        healthy_again, GOOD, settings, send=send_on_recovery
    )
    send_on_recovery.assert_awaited_once()
    assert "服務已恢復正常" in send_on_recovery.await_args_list[0].args[2]
    assert cleared.pending is None


def test_loop_keeps_state_in_memory_when_save_state_fails(
    settings, monkeypatch, tmp_path, capsys
):
    unwritable = tmp_path / "state_is_dir"
    unwritable.mkdir()
    send = AsyncMock()
    monkeypatch.setattr(wd, "send_message", send)
    monkeypatch.setattr(wd, "probe_redis", Mock(return_value=BAD.results[0]))

    def _run_four(run_once, **_kwargs):
        for _ in range(4):
            run_once()

    monkeypatch.setattr(wd, "run_loop", _run_four)
    assert (
        wd.main(
            [
                "loop",
                "--state-file",
                str(unwritable),
                "--fail-after",
                "2",
                "--checks",
                "redis",
            ]
        )
        == 0
    )
    assert send.await_count == 1
    err = capsys.readouterr().err
    assert "failed to save state" in err
    assert "IsADirectoryError" in err
    assert str(unwritable) not in err


def test_second_loop_exits_nonzero_when_lock_is_held(tmp_path):
    state_file = tmp_path / "watchdog-state.json"
    env = os.environ.copy()
    env["API_TOKEN"] = "test-token"
    env["TELEGRAM_BOT_TOKEN"] = ""
    env["TELEGRAM_CHAT_ID"] = ""
    env["SCHEDULER_HEARTBEAT_PATH"] = str(tmp_path / "heartbeat")
    (tmp_path / "heartbeat").touch()
    cmd = [
        sys.executable,
        "-m",
        "ccas.tools.host_watchdog",
        "loop",
        "--state-file",
        str(state_file),
        "--checks",
        "scheduler",
        "--interval",
        "60",
    ]
    cwd = Path(__file__).resolve().parents[3]
    first = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait briefly for the first loop to emit its initial report line.
        wait_until(
            lambda: state_file.exists() or first.poll() is not None, "first loop start"
        )
        assert first.poll() is None, first.stderr.read() if first.stderr else "exited"
        second = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_SECONDS,
        )
        assert second.returncode != 0
        assert "already running" in second.stderr.lower()
    finally:
        first.terminate()
        try:
            first.wait(timeout=HANG_GUARD_SECONDS)
        except subprocess.TimeoutExpired:
            first.kill()


def test_loop_prints_report_only_on_first_cycle_and_failing_change(
    settings, monkeypatch, tmp_path, capsys
):
    bad_redis = wd.CheckResult("redis", False, "no PONG from Redis")
    good_redis = wd.CheckResult("redis", True, "PONG")
    bad_api = wd.CheckResult("api", False, "HTTP 503")
    good_api = wd.CheckResult("api", True, "HTTP 200")
    monkeypatch.setattr(
        wd,
        "probe_redis",
        Mock(
            side_effect=[
                good_redis,
                good_redis,
                bad_redis,
                bad_redis,
                good_redis,
                good_redis,
                good_redis,
            ]
        ),
    )
    monkeypatch.setattr(
        wd,
        "probe_api",
        Mock(
            side_effect=[
                good_api,
                good_api,
                good_api,
                good_api,
                bad_api,
                good_api,
                good_api,
            ]
        ),
    )

    def _run_seven(run_once, **_kwargs):
        for _ in range(7):
            run_once()

    monkeypatch.setattr(wd, "run_loop", _run_seven)
    state_file = tmp_path / "watchdog-state.json"
    assert (
        wd.main(
            [
                "loop",
                "--state-file",
                str(state_file),
                "--checks",
                "redis,api",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    headers = [line for line in out.splitlines() if line.startswith("ccas watchdog:")]
    assert headers == [
        "ccas watchdog: ok",
        "ccas watchdog: FAILING (redis)",
        "ccas watchdog: FAILING (api)",
        "ccas watchdog: ok",
    ]


def test_notify_cli_resends_pending_after_failed_send(
    settings, monkeypatch, tmp_path, capsys
):
    send = AsyncMock(side_effect=[RuntimeError("boom"), None])
    monkeypatch.setattr(wd, "send_message", send)
    monkeypatch.setattr(wd, "probe_redis", Mock(side_effect=[BAD.results[0]] * 3))
    path = tmp_path / "state.json"
    args = [
        "notify",
        "--state-file",
        str(path),
        "--fail-after",
        "1",
        "--checks",
        "redis",
    ]

    assert wd.main(args) == 1
    assert send.await_count == 1
    assert json.loads(path.read_text())["pending"] == "alert"
    assert "will retry on the next run" in capsys.readouterr().err

    assert wd.main(args) == 1
    assert send.await_count == 2
    assert json.loads(path.read_text())["pending"] is None

    assert wd.main(args) == 1
    assert send.await_count == 2


def test_probe_success_paths(monkeypatch):
    monkeypatch.setattr("httpx.get", Mock(return_value=Mock(status_code=200)))
    assert wd.probe_api(8000) == wd.CheckResult("api", True, "HTTP 200")

    monkeypatch.setattr("httpx.get", Mock(return_value=Mock(status_code=401)))
    assert wd.probe_mcp_http(8001) == wd.CheckResult("mcp-http", True, "HTTP 401")

    client = Mock()
    monkeypatch.setattr("redis.Redis.from_url", Mock(return_value=client))
    monkeypatch.setattr(wd.Worker, "all", Mock(return_value=[object()]))
    assert wd.probe_worker("redis://localhost:6379/0") == wd.CheckResult(
        "worker", True, "1 worker(s) registered"
    )


def test_loop_writes_pid_file_after_lock_and_removes_on_sigterm(tmp_path):
    state_file = tmp_path / "watchdog-state.json"
    pid_file = tmp_path / "watchdog.pid"
    heartbeat = tmp_path / "heartbeat"
    heartbeat.touch()
    env = os.environ.copy()
    env["API_TOKEN"] = "test-token"
    env["TELEGRAM_BOT_TOKEN"] = ""
    env["TELEGRAM_CHAT_ID"] = ""
    env["SCHEDULER_HEARTBEAT_PATH"] = str(heartbeat)
    cmd = [
        sys.executable,
        "-m",
        "ccas.tools.host_watchdog",
        "loop",
        "--state-file",
        str(state_file),
        "--pid-file",
        str(pid_file),
        "--checks",
        "scheduler",
        "--interval",
        "60",
    ]
    cwd = Path(__file__).resolve().parents[3]
    first = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_until(
            lambda: pid_file.exists() or first.poll() is not None, "first loop start"
        )
        assert first.poll() is None, first.stderr.read() if first.stderr else "exited"
        assert pid_file.read_text(encoding="ascii").strip() == str(first.pid)
        assert (pid_file.stat().st_mode & 0o777) == 0o600

        # A second loop must fail flock without touching the live pidfile.
        second = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_SECONDS,
        )
        assert second.returncode != 0
        assert "already running" in second.stderr.lower()
        assert pid_file.read_text(encoding="ascii").strip() == str(first.pid)

        first.send_signal(signal.SIGTERM)
        assert first.wait(timeout=HANG_GUARD_SECONDS) == 0
        assert not pid_file.exists()
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=HANG_GUARD_SECONDS)
