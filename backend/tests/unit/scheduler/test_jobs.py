"""Reminder and budget scheduler adapters.

Pipeline submission is covered through its shared module and SQLite-backed
scheduler integration tests rather than duplicated session mock call counts.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ccas.scheduler.jobs import (
    run_budget_evaluator_sync,
    run_payment_reminders_sync,
)


def _make_db_mocks(run_obj: object | None = None):
    """建立 async session factory / engine mocks。"""
    session = MagicMock()
    session.commit = AsyncMock()
    session.get = AsyncMock(return_value=run_obj)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    engine = MagicMock()
    engine.dispose = AsyncMock()
    return factory, engine, session


def _run_reminders(result=None, side_effect=None):
    """以完整 mock 環境執行 run_payment_reminders_sync，回傳觀測點。"""
    factory, engine, session = _make_db_mocks()
    reminders = AsyncMock(return_value=result, side_effect=side_effect)
    with (
        patch("ccas.scheduler.reminders.send_payment_reminders", reminders),
        patch("ccas.storage.database.get_session_factory", return_value=factory),
        patch("ccas.storage.database.get_engine", return_value=engine),
    ):
        if side_effect is not None:
            with pytest.raises(type(side_effect)):
                run_payment_reminders_sync()
            return {"engine": engine, "session": session, "reminders": reminders}
        out = run_payment_reminders_sync()
        return {
            "result": out,
            "engine": engine,
            "session": session,
            "reminders": reminders,
        }


class TestRunPaymentRemindersSync:
    """同步封裝：開 session → 呼叫 send_payment_reminders → dispose engine。"""

    def test_returns_result_and_disposes_engine(self):
        env = _run_reminders(result={"sent": 2, "skipped": 1})
        assert env["result"] == {"sent": 2, "skipped": 1}
        env["reminders"].assert_awaited_once_with(env["session"])
        env["engine"].dispose.assert_awaited_once()

    def test_reraises_on_failure(self):
        env = _run_reminders(side_effect=RuntimeError("reminder boom"))
        # P0-8: 即使失敗仍須於 finally dispose engine，避免綁定已關閉 loop 的連線殘留
        env["engine"].dispose.assert_awaited_once()


def _run_budget(result=None, side_effect=None):
    """以完整 mock 環境執行 run_budget_evaluator_sync，回傳觀測點。"""
    factory, engine, session = _make_db_mocks()
    evaluator = AsyncMock(return_value=result, side_effect=side_effect)
    with (
        patch("ccas.scheduler.budget_evaluator.evaluate_budgets", evaluator),
        patch("ccas.storage.database.get_session_factory", return_value=factory),
        patch("ccas.storage.database.get_engine", return_value=engine),
    ):
        if side_effect is not None:
            with pytest.raises(type(side_effect)):
                run_budget_evaluator_sync()
            return {"engine": engine, "session": session, "evaluator": evaluator}
        out = run_budget_evaluator_sync()
        return {
            "result": out,
            "engine": engine,
            "session": session,
            "evaluator": evaluator,
        }


class TestRunBudgetEvaluatorSync:
    """同步封裝：開 session → 呼叫 evaluate_budgets → dispose engine。"""

    def test_returns_result_and_disposes_engine(self):
        env = _run_budget(result={"alerts_triggered": 3, "skipped": 4})
        assert env["result"] == {"alerts_triggered": 3, "skipped": 4}
        env["evaluator"].assert_awaited_once_with(env["session"])
        env["engine"].dispose.assert_awaited_once()

    def test_reraises_on_failure(self):
        env = _run_budget(side_effect=RuntimeError("budget boom"))
        env["engine"].dispose.assert_awaited_once()


@pytest.fixture
def gmail_check(tmp_path):
    from tests.conftest import build_test_settings

    factory, engine, _ = _make_db_mocks()
    settings = build_test_settings(
        gmail_token_path=str(tmp_path / "token.json"),
        master_key_path=tmp_path / "secrets" / "master.key",
    )
    with (
        patch("ccas.scheduler.jobs.get_settings", return_value=settings),
        patch("ccas.gmail_auth_alerts.run_gmail_auth_check") as check,
        patch("ccas.storage.database.get_session_factory", return_value=factory),
        patch("ccas.storage.database.get_engine", return_value=engine),
    ):
        yield check, engine


class TestRunGmailAuthCheckSync:
    def test_returns_result_and_disposes_engine(self, gmail_check):
        from ccas.gmail_auth_alerts import GmailAuthNotifyResult
        from ccas.scheduler import jobs

        check, engine = gmail_check
        check.return_value = GmailAuthNotifyResult(sent=1)
        assert jobs.run_gmail_auth_check_sync() == {
            "sent": 1,
            "failed": 0,
            "skipped": 0,
        }
        engine.dispose.assert_awaited_once()

    def test_reraises_on_failure(self, gmail_check):
        from ccas.scheduler import jobs

        check, engine = gmail_check
        check.side_effect = RuntimeError
        with pytest.raises(RuntimeError):
            jobs.run_gmail_auth_check_sync()
        engine.dispose.assert_awaited_once()

    def test_does_not_enqueue_pipeline(self, tmp_path):
        import json

        from google.auth.exceptions import RefreshError

        from ccas.outbox import Outbox
        from ccas.scheduler import jobs
        from tests.conftest import build_test_settings
        from tests.unit.conftest import FakeTransport

        factory, engine, session = _make_db_mocks()
        token_path = tmp_path / "token.json"
        token_path.write_text(json.dumps({"refresh_token": "1//fake-refresh"}))
        settings = build_test_settings(
            gmail_token_path=str(token_path),
            master_key_path=tmp_path / "secrets" / "master.key",
        )
        transport = FakeTransport()
        with (
            patch("ccas.scheduler.jobs.get_settings", return_value=settings),
            patch("ccas.storage.database.get_session_factory", return_value=factory),
            patch("ccas.storage.database.get_engine", return_value=engine),
            patch(
                "ccas.outbox.Outbox.from_settings",
                return_value=Outbox(session, transport),
            ),
            patch(
                "ccas.ingestor.auth.Credentials.from_authorized_user_info"
            ) as creds_factory,
            patch("ccas.ingestor.job.build_gmail_service") as build_service,
            patch("ccas.investments.collector.build_gmail_service") as build_broker,
            patch.object(jobs, "Queue") as queue,
            patch.object(jobs, "submit_pipeline") as submit,
        ):
            creds_factory.return_value.refresh.side_effect = RefreshError(
                "invalid_grant"
            )
            assert jobs.run_gmail_auth_check_sync() == {
                "sent": 1,
                "failed": 0,
                "skipped": 0,
            }
            assert len(transport.sent) == 1
            build_service.assert_not_called()
            build_broker.assert_not_called()
            queue.assert_not_called()
            submit.assert_not_called()
            engine.dispose.assert_awaited_once()
