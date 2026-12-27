"""Integration tests for ``/api/reminders/*`` settings endpoints.

bills-management-and-insights §5.5：CRUD settings + test push 端點覆蓋。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.services.payment_reminders import (
    build_due_reminder,
    load_bill_for_reminder,
    render_reminder_message,
)
from ccas.storage.models import (
    BankConfig,
    Bill,
    BillForeignBalance,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
)
from tests.integration.conftest import auth_headers


def _telegram_configured():
    settings = get_settings()
    return patch.multiple(
        settings,
        telegram_bot_token=SecretStr("token"),
        telegram_chat_id="chat",
    )


async def test_loaded_bill_can_render_reminder_after_expunge(
    db_session: AsyncSession,
) -> None:
    bill = await _seed_bill(db_session, bank_code="ESUN")
    db_session.add(
        BillForeignBalance(
            bill_id=bill.id,
            currency="JPY",
            total_amount=Decimal("6000.00"),
            min_payment=Decimal("3500.00"),
        )
    )
    await db_session.commit()
    db_session.expire(bill, ["foreign_balances"])

    loaded_bill = await load_bill_for_reminder(db_session, bill.id)

    assert loaded_bill is not None
    assert "foreign_balances" not in inspect(loaded_bill).unloaded
    db_session.expunge(loaded_bill)
    reminder = build_due_reminder(loaded_bill, 3)
    message = render_reminder_message(reminder, "玉山銀行")

    assert "$12,345 / JPY 6,000.00" in message


async def _seed_setting(
    session: AsyncSession, bill: Bill, channel: ReminderChannel
) -> None:
    session.add(
        ReminderSetting(
            bill_id=bill.id, enabled=True, days_before=[3, 1], channel=channel
        )
    )
    await session.commit()


async def _seed_bill(
    session: AsyncSession,
    *,
    bank_code: str = "CTBC",
    billing_month: str = "2026-05",
    days_until_due: int = 5,
) -> Bill:
    bank = BankConfig(
        bank_code=bank_code,
        bank_name=f"{bank_code}-name",
        gmail_filter=f"from:{bank_code.lower()}",
    )
    session.add(bank)
    bill = Bill(
        bank_code=bank_code,
        billing_month=billing_month,
        total_amount=12345,
        due_date=date.today() + timedelta(days=days_until_due),
        is_paid=False,
    )
    session.add(bill)
    await session.commit()
    await session.refresh(bill)
    return bill


class TestListReminderSettings:
    async def test_empty_state_when_no_bills(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await client.get("/api/reminders/settings", headers=auth_headers())
        assert resp.status_code == 200
        assert resp.json()["data"] == []

    async def test_lists_unpaid_bills_with_default_settings(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)

        resp = await client.get("/api/reminders/settings", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["bill_id"] == bill.id
        assert data[0]["bank_code"] == "CTBC"
        assert data[0]["bank_name"] == "CTBC-name"
        assert data[0]["enabled"] is True
        assert data[0]["days_before"] == [3, 1]
        assert data[0]["channel"] == "telegram"
        assert data[0]["has_setting"] is False

    async def test_lists_persisted_setting(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        db_session.add(
            ReminderSetting(
                bill_id=bill.id,
                enabled=False,
                days_before=[7, 1],
                channel=ReminderChannel.BOTH,
            )
        )
        await db_session.commit()

        resp = await client.get("/api/reminders/settings", headers=auth_headers())
        data = resp.json()["data"]
        assert data[0]["enabled"] is False
        assert data[0]["days_before"] == [7, 1]
        assert data[0]["channel"] == "both"
        assert data[0]["has_setting"] is True


class TestUpdateReminderSetting:
    async def test_creates_setting_when_absent(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)

        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"enabled": False, "days_before": [5], "channel": "ui_banner"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["enabled"] is False
        assert resp.json()["data"]["days_before"] == [5]
        assert resp.json()["data"]["channel"] == "ui_banner"

        # DB 已寫入
        stmt = select(ReminderSetting).where(ReminderSetting.bill_id == bill.id)
        row = (await db_session.execute(stmt)).scalar_one()
        assert row.enabled is False
        assert row.days_before == [5]

    async def test_partial_update(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        db_session.add(
            ReminderSetting(
                bill_id=bill.id,
                enabled=True,
                days_before=[3, 1],
                channel=ReminderChannel.TELEGRAM,
            )
        )
        await db_session.commit()

        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"enabled": False},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["enabled"] is False
        assert resp.json()["data"]["days_before"] == [3, 1]
        assert resp.json()["data"]["channel"] == "telegram"

    async def test_404_when_bill_missing(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await client.put(
            "/api/reminders/9999/settings",
            json={"enabled": False},
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_422_invalid_days_before(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"days_before": [0, -1]},
            headers=auth_headers(),
        )
        assert resp.status_code == 422

    async def test_422_days_before_above_30(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"days_before": [31]},
            headers=auth_headers(),
        )
        assert resp.status_code == 422

    async def test_accepts_due_day_and_none_channel(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"days_before": [0], "channel": "none"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["days_before"] == [0]
        assert resp.json()["data"]["channel"] == "none"

    async def test_unauthenticated(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        resp = await client.put(
            f"/api/reminders/{bill.id}/settings",
            json={"enabled": False},
        )
        assert resp.status_code in (401, 403)


class TestPushReminderTest:
    async def test_pushes_via_telegram_when_channel_telegram(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)

        with patch(
            "ccas.api.routers.reminders_settings.send_message",
            new=AsyncMock(return_value=None),
        ) as mock_send:
            resp = await client.post(
                f"/api/reminders/{bill.id}/test",
                headers=auth_headers(),
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["sent"] is True
        assert resp.json()["data"]["channel"] == "telegram"
        assert mock_send.await_count == 1
        assert mock_send.await_args is not None
        _, _, text = mock_send.await_args.args
        assert text.startswith("[測試] ")

    async def test_pushes_foreign_balances_in_test_telegram_reminder(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session, bank_code="ESUN")
        db_session.add(
            BillForeignBalance(
                bill_id=bill.id,
                currency="JPY",
                total_amount=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            )
        )
        await db_session.commit()

        with (
            _telegram_configured(),
            patch(
                "ccas.api.routers.reminders_settings.send_message",
                new=AsyncMock(return_value=None),
            ) as mock_send,
        ):
            resp = await client.post(
                f"/api/reminders/{bill.id}/test",
                headers=auth_headers(),
            )
        assert resp.status_code == 200, resp.text
        assert mock_send.await_count == 1
        assert mock_send.await_args is not None
        _, _, text = mock_send.await_args.args
        assert "$12,345 / JPY 6,000.00" in text

    async def test_ui_banner_channel_writes_short_lived_test_banner(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        await _seed_setting(db_session, bill, ReminderChannel.UI_BANNER)

        with patch(
            "ccas.api.routers.reminders_settings.send_message",
            new=AsyncMock(return_value=None),
        ) as mock_send:
            resp = await client.post(
                f"/api/reminders/{bill.id}/test",
                headers=auth_headers(),
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["channel"] == "ui_banner"
        assert resp.json()["data"]["sent"] is True
        assert mock_send.await_count == 0
        banner = (
            await db_session.execute(
                select(ReminderBanner).where(ReminderBanner.bill_id == bill.id)
            )
        ).scalar_one()
        assert banner.kind == "test"
        ttl = banner.expires_at - banner.created_at
        assert timedelta(minutes=9) < ttl <= timedelta(minutes=10)

    async def test_both_channel_pushes_telegram_and_writes_banner(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        await _seed_setting(db_session, bill, ReminderChannel.BOTH)

        with (
            _telegram_configured(),
            patch(
                "ccas.api.routers.reminders_settings.send_message",
                new=AsyncMock(return_value=None),
            ) as mock_send,
        ):
            resp = await client.post(
                f"/api/reminders/{bill.id}/test",
                headers=auth_headers(),
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["sent"] is True
        assert mock_send.await_count == 1
        kinds = (
            (
                await db_session.execute(
                    select(ReminderBanner.kind).where(ReminderBanner.bill_id == bill.id)
                )
            )
            .scalars()
            .all()
        )
        assert list(kinds) == ["test"]

    async def test_paid_bill_gets_no_test_banner(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        bill.is_paid = True
        await _seed_setting(db_session, bill, ReminderChannel.UI_BANNER)

        resp = await client.post(
            f"/api/reminders/{bill.id}/test",
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["sent"] is False
        assert "已繳" in resp.json()["data"]["detail"]
        count = (
            await db_session.execute(
                select(ReminderBanner).where(ReminderBanner.bill_id == bill.id)
            )
        ).all()
        assert count == []

    async def test_none_channel_sends_nothing(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        bill = await _seed_bill(db_session)
        await _seed_setting(db_session, bill, ReminderChannel.NONE)

        with patch(
            "ccas.api.routers.reminders_settings.send_message",
            new=AsyncMock(return_value=None),
        ) as mock_send:
            resp = await client.post(
                f"/api/reminders/{bill.id}/test",
                headers=auth_headers(),
            )
        assert resp.status_code == 200
        assert resp.json()["data"]["channel"] == "none"
        assert resp.json()["data"]["sent"] is False
        assert mock_send.await_count == 0

    async def test_404_when_bill_missing(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await client.post(
            "/api/reminders/9999/test",
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_telegram_failure_returns_safe_message_without_leaking_token(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """P0-1: Test push failures never expose raw exception text or bot token."""
        import httpx

        bill = await _seed_bill(db_session)
        secret_token = "123456789:AAH_secret-bot-token"
        url = f"https://api.telegram.org/bot{secret_token}/sendMessage"
        req = httpx.Request("POST", url)
        failures = [
            httpx.HTTPStatusError(
                f"400 for url '{url}'",
                request=req,
                response=httpx.Response(400, request=req),
            ),
            httpx.ConnectError(f"connect failed for {url}", request=req),
        ]

        settings = get_settings()
        with patch.multiple(
            settings,
            telegram_bot_token=SecretStr(secret_token),
            telegram_chat_id="chat",
        ):
            for err in failures:
                with patch(
                    "ccas.api.routers.reminders_settings.send_message",
                    new=AsyncMock(side_effect=err),
                ):
                    resp = await client.post(
                        f"/api/reminders/{bill.id}/test",
                        headers=auth_headers(),
                    )
                assert resp.status_code == 200
                data = resp.json()["data"]
                assert data["sent"] is False
                assert secret_token not in data["detail"]
                assert "api.telegram.org" not in data["detail"]
