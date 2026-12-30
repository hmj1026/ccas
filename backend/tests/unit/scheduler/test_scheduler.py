"""排程工作註冊測試。

5.4: 驗證 pipeline 工作與付款提醒工作均被正確註冊。
"""

import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED

from ccas.scheduler.__main__ import (
    _on_job_error,
    _on_job_missed,
    _touch_heartbeat,
    main,
)
from ccas.scheduler.jobs import (
    trigger_broker_collection_via_rq,
    trigger_pipeline_via_rq,
)


def _run_main_with_mock_scheduler() -> MagicMock:
    """以 mock BlockingScheduler 執行 main()，回傳 scheduler class mock。"""
    mock_scheduler = MagicMock()
    mock_scheduler.start.side_effect = KeyboardInterrupt

    with (
        patch(
            "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
        ) as mock_cls,
        patch("ccas.scheduler.__main__.signal.signal"),
        patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
    ):
        try:
            main()
        except KeyboardInterrupt, SystemExit:
            pass

    mock_cls.scheduler_instance = mock_scheduler
    return mock_cls


class TestSchedulerJobRegistration:
    """5.4: 驗證 scheduler 註冊了 pipeline 觸發與付款提醒兩個工作。"""

    def test_scheduler_registers_both_jobs(self):
        """scheduler.main() 應註冊六個預設工作。"""
        mock_scheduler = MagicMock()
        # start() 會 block，所以讓它拋出 KeyboardInterrupt 來結束
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        # 包含 Gmail 授權驗證與 heartbeat
        assert mock_scheduler.add_job.call_count == 6

        # 收集註冊的 job IDs
        job_ids = set()
        for call in mock_scheduler.add_job.call_args_list:
            job_ids.add(call.kwargs.get("id") or call[1].get("id"))

        assert "daily_pipeline" in job_ids
        assert "daily_broker_collection" in job_ids
        assert "daily_payment_reminders" in job_ids
        assert "daily_budget_evaluator" in job_ids

    def test_pipeline_job_uses_cron_trigger(self):
        """pipeline 工作使用 cron trigger，每日午夜。"""
        mock_scheduler = MagicMock()
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        pipeline_call = None
        for call in mock_scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "daily_pipeline":
                pipeline_call = call
                break

        assert pipeline_call is not None
        # 第二個位置參數是 trigger type
        assert pipeline_call.args[1] == "cron"
        assert pipeline_call.kwargs["hour"] == 0
        assert pipeline_call.kwargs["minute"] == 0

    def test_reminders_job_runs_at_9am(self):
        """付款提醒工作在每日早上 9 點執行。"""
        mock_scheduler = MagicMock()
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        reminders_call = None
        for call in mock_scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "daily_payment_reminders":
                reminders_call = call
                break

        assert reminders_call is not None
        assert reminders_call.kwargs["hour"] == 9
        assert reminders_call.kwargs["minute"] == 0

    def test_heartbeat_job_registered(self, tmp_path: Path):
        """heartbeat job 以 30s interval 註冊，docker compose §1.11 healthcheck 依賴
        scheduler 持續寫入 ${CCAS_DATA_LOCATION}/scheduler-heartbeat 來確認存活。
        """
        mock_scheduler = MagicMock()
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        heartbeat_call = None
        for call in mock_scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "scheduler_heartbeat":
                heartbeat_call = call
                break

        assert heartbeat_call is not None
        assert heartbeat_call.args[1] == "interval"
        assert heartbeat_call.kwargs["seconds"] == 30

    def test_touch_heartbeat_creates_and_updates(self, tmp_path: Path):
        """_touch_heartbeat 首次建立檔案、二次更新 mtime；目錄不存在時自動 mkdir。"""
        target = tmp_path / "nested" / "scheduler-heartbeat"

        _touch_heartbeat(target)
        assert target.is_file()
        first_mtime = target.stat().st_mtime

        # 強制改 mtime 模擬時間流逝
        os.utime(target, (first_mtime - 60, first_mtime - 60))

        _touch_heartbeat(target)
        assert target.stat().st_mtime > first_mtime - 60

    def test_main_logs_warning_when_initial_heartbeat_touch_fails(self, caplog):
        """Issue #9: read-only fs / permission-denied 時不應讓 scheduler 直接
        crash。Eager touch 失敗時記 warning，讓 30s interval job 後續重試；
        operator 看到 log 才知道要修檔案系統權限。
        """
        import logging

        mock_scheduler = MagicMock()
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            # configure_logging() resets handlers, dropping pytest's caplog
            # listener. Stub it so caplog can observe the warning record.
            patch("ccas.scheduler.__main__.configure_logging"),
            # Single-shot side_effect: only the eager touch fails. The interval
            # job's ``partial(_touch_heartbeat, ...)`` (registered after) would
            # wrap the real function in production; the mocked ``add_job`` here
            # never invokes the partial so this is mostly cosmetic — but it
            # keeps the patch scoped to what the test actually asserts.
            patch(
                "ccas.scheduler.__main__._touch_heartbeat",
                side_effect=[PermissionError(13, "Permission denied")],
            ),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
            caplog.at_level(logging.WARNING, logger="ccas.scheduler.__main__"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        # Scheduler must still start (interval job will retry the touch every 30s)
        mock_scheduler.start.assert_called_once()

        # Warning must be logged so the operator sees the cause
        warnings = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "heartbeat" in rec.getMessage()
        ]
        assert warnings, (
            "expected at least one heartbeat-related warning log when "
            "_touch_heartbeat raises OSError"
        )

    def test_budget_evaluator_runs_at_2am(self):
        """預算評估在每日凌晨 2 點執行（§6.7）。"""
        mock_scheduler = MagicMock()
        mock_scheduler.start.side_effect = KeyboardInterrupt

        with (
            patch(
                "ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler
            ),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        evaluator_call = None
        for call in mock_scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "daily_budget_evaluator":
                evaluator_call = call
                break

        assert evaluator_call is not None
        assert evaluator_call.args[1] == "cron"
        assert evaluator_call.kwargs["hour"] == 2
        assert evaluator_call.kwargs["minute"] == 0

    def test_broker_collection_job_runs_at_0030(self):
        """券商對帳單收取工作在每日 00:30 執行。"""
        mock_cls = _run_main_with_mock_scheduler()
        scheduler = mock_cls.scheduler_instance

        broker_call = next(
            (
                call
                for call in scheduler.add_job.call_args_list
                if call.kwargs.get("id") == "daily_broker_collection"
            ),
            None,
        )
        assert broker_call is not None
        assert broker_call.args[0] is trigger_broker_collection_via_rq
        assert broker_call.args[1] == "cron"
        assert broker_call.kwargs["hour"] == 0
        assert broker_call.kwargs["minute"] == 30

    def test_startup_log_lists_registered_jobs(self, caplog):
        """啟動 log 由真實 BlockingScheduler.get_jobs() 動態產生。"""
        import logging

        from apscheduler.schedulers.blocking import BlockingScheduler

        with (
            patch.object(BlockingScheduler, "start", side_effect=KeyboardInterrupt),
            patch("ccas.scheduler.__main__.signal.signal"),
            patch("ccas.scheduler.__main__.configure_logging"),
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
            caplog.at_level(logging.INFO, logger="ccas.scheduler.__main__"),
        ):
            try:
                main()
            except KeyboardInterrupt, SystemExit:
                pass

        assert any(
            "Starting scheduler with 6 jobs:" in rec.getMessage()
            and "gmail_auth_check" in rec.getMessage()
            and "daily_broker_collection" in rec.getMessage()
            and "daily_pipeline" in rec.getMessage()
            for rec in caplog.records
        )

    def test_pipeline_job_targets_rq_trigger(self):
        """pipeline 工作直接 enqueue RQ（不再經 HTTP API）。"""
        mock_cls = _run_main_with_mock_scheduler()
        scheduler = mock_cls.scheduler_instance

        pipeline_call = None
        for call in scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "daily_pipeline":
                pipeline_call = call
                break

        assert pipeline_call is not None
        assert pipeline_call.args[0] is trigger_pipeline_via_rq


class TestSchedulerMisfirePolicy:
    """misfire 防護：job_defaults、heartbeat 覆寫與 missed listener。"""

    def test_scheduler_job_defaults(self):
        """BlockingScheduler 應設定 misfire_grace_time=3600、max_instances=1。"""
        mock_cls = _run_main_with_mock_scheduler()

        mock_cls.assert_called_once()
        job_defaults = mock_cls.call_args.kwargs["job_defaults"]
        assert job_defaults["misfire_grace_time"] == 3600
        assert job_defaults["max_instances"] == 1

    def test_heartbeat_overrides_misfire_grace_time(self):
        """heartbeat job 的 misfire_grace_time 應短於全域 1h 預設。"""
        mock_cls = _run_main_with_mock_scheduler()
        scheduler = mock_cls.scheduler_instance

        heartbeat_call = None
        for call in scheduler.add_job.call_args_list:
            if call.kwargs.get("id") == "scheduler_heartbeat":
                heartbeat_call = call
                break

        assert heartbeat_call is not None
        assert heartbeat_call.kwargs["misfire_grace_time"] < 3600

    def test_missed_job_listener_registered_before_start(self):
        """main() 應在 start() 前註冊 EVENT_JOB_MISSED + EVENT_JOB_ERROR listener。"""
        mock_cls = _run_main_with_mock_scheduler()
        scheduler = mock_cls.scheduler_instance

        # Both the missed-job and the job-error listeners must be registered.
        listener_calls = [
            (call.args[0], call.args[1])
            for call in scheduler.add_listener.call_args_list
        ]
        assert (_on_job_missed, EVENT_JOB_MISSED) in listener_calls
        assert (_on_job_error, EVENT_JOB_ERROR) in listener_calls
        # registered before the (blocking) start() call
        method_order = [name for name, *_ in scheduler.mock_calls]
        assert method_order.index("add_listener") < method_order.index("start")

    def test_on_job_missed_logs_warning(self, caplog):
        """_on_job_missed 應以 warning 記錄 job_id 與 scheduled_run_time。"""
        import logging

        event = MagicMock()
        event.job_id = "daily_pipeline"
        event.scheduled_run_time = "2026-06-11 00:00:00+00:00"

        with (
            patch("ccas.scheduler.__main__.run_missed_ingestion_check"),
            caplog.at_level(logging.WARNING, logger="ccas.scheduler.__main__"),
        ):
            _on_job_missed(event)

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings
        message = warnings[0].getMessage()
        assert "daily_pipeline" in message
        assert "2026-06-11 00:00:00+00:00" in message

    @pytest.mark.parametrize(
        ("job_id", "recorded"), [("daily_pipeline", True), ("payment_reminders", False)]
    )
    def test_only_a_missed_daily_pipeline_is_recorded(self, job_id, recorded):
        slot = datetime(2026, 6, 11, tzinfo=UTC)
        event = MagicMock(job_id=job_id, scheduled_run_time=slot)
        with patch("ccas.scheduler.__main__.run_missed_ingestion_check") as check:
            _on_job_missed(event)
        assert [c.kwargs for c in check.call_args_list] == (
            [{"missed_slot": slot}] if recorded else []
        )

    def test_failure_to_record_a_missed_pipeline_is_logged_not_raised(self, caplog):
        event = MagicMock(job_id="daily_pipeline")
        with patch(
            "ccas.scheduler.__main__.run_missed_ingestion_check",
            side_effect=RuntimeError("db down"),
        ):
            _on_job_missed(event)
        assert "Recording the missed daily ingestion failed" in caplog.text


def test_registers_gmail_auth_check_interval_job_running_at_startup():
    scheduler = _run_main_with_mock_scheduler().scheduler_instance
    job = next(
        c
        for c in scheduler.add_job.call_args_list
        if c.kwargs["id"] == "gmail_auth_check"
    )
    assert job.args[1] == "interval"
    assert job.kwargs["hours"] == 6
    assert job.kwargs["next_run_time"] is not None


def test_main_runs_missed_check_before_start_and_survives_its_failure(caplog):
    import logging

    mock_scheduler = MagicMock()
    call_order: list[str] = []

    def _fail_missed() -> None:
        call_order.append("missed_check")
        raise RuntimeError("db unavailable")

    def _start() -> None:
        call_order.append("start")
        raise KeyboardInterrupt

    mock_scheduler.start.side_effect = _start

    with (
        patch("ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler),
        patch("ccas.scheduler.__main__.signal.signal"),
        patch("ccas.scheduler.__main__.configure_logging"),
        patch(
            "ccas.scheduler.__main__.run_missed_ingestion_check",
            side_effect=_fail_missed,
        ),
        caplog.at_level(logging.ERROR, logger="ccas.scheduler.__main__"),
    ):
        try:
            main()
        except KeyboardInterrupt, SystemExit:
            pass

    assert call_order == ["missed_check", "start"]
    assert any(
        "Scheduler missed-ingestion check failed" in rec.getMessage()
        for rec in caplog.records
    )


def test_sigterm_during_missed_check_exits_without_calling_start():
    import signal

    import pytest

    mock_scheduler = MagicMock()
    mock_scheduler.running = False
    handlers: dict[int, object] = {}

    def _capture_signal(signum, handler):
        handlers[signum] = handler

    def _receive_sigterm_during_check() -> None:
        handler = handlers[signal.SIGTERM]
        assert callable(handler)
        handler(signal.SIGTERM, None)

    with (
        patch("ccas.scheduler.__main__.BlockingScheduler", return_value=mock_scheduler),
        patch("ccas.scheduler.__main__.signal.signal", side_effect=_capture_signal),
        patch("ccas.scheduler.__main__.configure_logging"),
        patch(
            "ccas.scheduler.__main__.run_missed_ingestion_check",
            side_effect=_receive_sigterm_during_check,
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    mock_scheduler.shutdown.assert_not_called()
    mock_scheduler.start.assert_not_called()
