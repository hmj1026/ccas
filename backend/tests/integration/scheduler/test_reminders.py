"""付款提醒整合測試。

5.6: 驗證只有 due_date 符合目標日期且未付的帳單會被選出並觸發通知。
5.7: 驗證同一帳單不會因同一提醒類型被重複通知。
"""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.messaging import TelegramRejectedError
from ccas.outbox import Outbox
from ccas.scheduler.reminders import send_payment_reminders
from ccas.services.payment_reminders import record_banner
from ccas.storage.models import (
    BankConfig,
    Bill,
    PaymentReminder,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
)


async def _reminder_count(session: AsyncSession, bill_id: int) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(PaymentReminder)
                .where(PaymentReminder.bill_id == bill_id)
            )
        ).scalar_one()
    )


class TestClaimBeforeSend:
    """R21：先 claim 後送 —— 送失敗應釋放 claim，下次排程可重送。"""

    @pytest.mark.asyncio
    async def test_send_failure_releases_claim_and_retries_next_run(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))

        # 第一次：send 失敗 → 不留下 claim
        failing = AsyncMock(side_effect=TelegramRejectedError("telegram down"))
        result1 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, failing)
        )
        assert result1["sent"] == 0
        assert await _reminder_count(db_session, bill.id) == 0, "失敗後不應殘留 claim"

        # 第二次：send 成功 → 補送並留下記錄
        ok = AsyncMock(return_value={"ok": True})
        result2 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, ok)
        )
        assert result2["sent"] == 1
        assert await _reminder_count(db_session, bill.id) == 1

    @pytest.mark.asyncio
    async def test_send_failure_does_not_break_following_bills(
        self, db_session: AsyncSession
    ) -> None:
        """一筆發送失敗後，同批後續帳單仍須正常送出（session 狀態不得被破壞）。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bank(db_session, "ESUN")
        first = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        second = await _seed_bill(
            db_session, bank_code="ESUN", due_date=today + timedelta(days=3)
        )
        transport = AsyncMock(
            side_effect=[TelegramRejectedError("telegram down"), None]
        )

        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1
        assert transport.await_count == 2
        assert await _reminder_count(db_session, first.id) == 0
        assert await _reminder_count(db_session, second.id) == 1


async def _seed_bank(session: AsyncSession, bank_code: str = "CTBC") -> None:
    session.add(
        BankConfig(
            bank_code=bank_code,
            bank_name="中國信託",
            gmail_filter="from:ctbc",
        )
    )
    await session.flush()


async def _seed_bill(
    session: AsyncSession,
    *,
    bank_code: str = "CTBC",
    due_date: date,
    is_paid: bool = False,
    due_date_estimated: bool = False,
    total_amount: int = 5000,
) -> Bill:
    bill = Bill(
        bank_code=bank_code,
        billing_month=due_date.strftime("%Y-%m"),
        total_amount=total_amount,
        due_date=due_date,
        is_paid=is_paid,
        due_date_estimated=due_date_estimated,
    )
    session.add(bill)
    await session.commit()
    # Detached, so a later write lock does not expire what the test reads.
    session.expunge(bill)
    return bill


class TestPaymentReminderQuery:
    """5.6: 驗證付款提醒查詢邏輯。"""

    @pytest.mark.asyncio
    async def test_finds_bills_due_in_3_days(self, db_session: AsyncSession):
        """3 天後到期的未付帳單應被提醒。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=3))

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 1
        mock_send.assert_called_once()

    @pytest.mark.asyncio
    async def test_finds_bills_due_in_1_day(self, db_session: AsyncSession):
        """1 天後到期的未付帳單應被提醒。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=1))

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 1

    @pytest.mark.asyncio
    async def test_ignores_paid_bills(self, db_session: AsyncSession):
        """已付帳單不應被提醒。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=3), is_paid=True)

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0
        mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_ignores_bills_due_in_2_days(self, db_session: AsyncSession):
        """2 天後到期的帳單不在提醒範圍（只有 3 天與 1 天）。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=2))

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0

    @pytest.mark.asyncio
    async def test_no_bills_runs_silently(self, db_session: AsyncSession):
        """無符合條件帳單時應靜默完成。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0
        assert result["skipped"] == 0

    @pytest.mark.asyncio
    async def test_both_3day_and_1day_reminders_sent(self, db_session: AsyncSession):
        """同時有 3 天與 1 天到期帳單時，兩者都應被提醒。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=3))
        # 需要第二間銀行來避免 unique constraint
        db_session.add(
            BankConfig(
                bank_code="ESUN",
                bank_name="玉山銀行",
                gmail_filter="from:esun",
            )
        )
        await db_session.flush()
        await _seed_bill(
            db_session, bank_code="ESUN", due_date=today + timedelta(days=1)
        )

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 2


class TestDuplicateReminderProtection:
    """5.7: 驗證同一帳單不會因同一提醒類型被重複通知。"""

    @pytest.mark.asyncio
    async def test_already_reminded_bill_is_skipped(self, db_session: AsyncSession):
        """已發送過 3 天提醒的帳單不再重複發送。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))

        # 預先插入提醒記錄
        db_session.add(PaymentReminder(bill_id=bill.id, reminder_type="3day"))
        await db_session.commit()

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0
        assert result["skipped"] == 1
        mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_3day_reminder_does_not_block_1day(self, db_session: AsyncSession):
        """3 天提醒與 1 天提醒互相獨立。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=1))

        # 已有 3day 提醒
        db_session.add(PaymentReminder(bill_id=bill.id, reminder_type="3day"))
        await db_session.commit()

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        # 1day 提醒仍應發送
        assert result["sent"] == 1

    @pytest.mark.asyncio
    async def test_running_twice_doesnt_duplicate(self, db_session: AsyncSession):
        """連續執行兩次，第二次應跳過已提醒的帳單。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(db_session, due_date=today + timedelta(days=3))

        mock_send = AsyncMock(return_value={"ok": True})
        result1 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )
        result2 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result1["sent"] == 1
        assert result2["sent"] == 0
        assert result2["skipped"] == 1


class TestEstimatedDueDateWidenedWindow:
    """ctbc-due-date-estimate-flag：估算到期日的放寬比對窗。"""

    @pytest.mark.asyncio
    async def test_estimated_bill_outside_exact_window_still_reminded(
        self, db_session: AsyncSession
    ):
        """估算到期日落在放寬窗（非精確 3/1 天）的帳單仍應被提醒。

        due_date = today+5（高估）對精確比對不符（3 天 / 1 天皆不中），但因
        due_date_estimated=True，3day pass 的放寬窗 [today+3, today+6] 命中。
        """
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(
            db_session,
            due_date=today + timedelta(days=5),
            due_date_estimated=True,
        )

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] >= 1

    @pytest.mark.asyncio
    async def test_non_estimated_bill_outside_exact_window_not_reminded(
        self, db_session: AsyncSession
    ):
        """非估算帳單即使落在放寬窗範圍也不放寬，維持精確比對行為。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(
            db_session,
            due_date=today + timedelta(days=5),
            due_date_estimated=False,
        )

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0
        mock_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_estimated_bill_widened_send_is_idempotent(
        self, db_session: AsyncSession
    ):
        """放寬窗不破壞 idempotency：連續兩次執行第二次不重送。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(
            db_session,
            due_date=today + timedelta(days=5),
            due_date_estimated=True,
        )

        mock_send = AsyncMock(return_value={"ok": True})
        result1 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )
        result2 = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result1["sent"] >= 1
        # 第二次同 (bill, reminder_type) 已被 claim，不重送。
        assert result2["sent"] == 0

    @pytest.mark.asyncio
    async def test_estimated_bill_paid_not_reminded(self, db_session: AsyncSession):
        """已付的估算帳單不應被提醒（維持 is_paid 過濾）。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bill(
            db_session,
            due_date=today + timedelta(days=5),
            due_date_estimated=True,
            is_paid=True,
        )

        mock_send = AsyncMock(return_value={"ok": True})
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, mock_send)
        )

        assert result["sent"] == 0
        mock_send.assert_not_called()


async def _seed_setting(
    session: AsyncSession,
    bill: Bill,
    *,
    enabled: bool = True,
    days_before: list[int] | None = None,
    channel: ReminderChannel = ReminderChannel.TELEGRAM,
) -> None:
    session.add(
        ReminderSetting(
            bill_id=bill.id,
            enabled=enabled,
            days_before=[3, 1] if days_before is None else days_before,
            channel=channel,
        )
    )
    await session.flush()


async def _banner_kinds(session: AsyncSession, bill_id: int) -> list[str]:
    rows = await session.execute(
        select(ReminderBanner.kind).where(ReminderBanner.bill_id == bill_id)
    )
    return sorted(rows.scalars().all())


class TestRemindersFollowSettings:
    """scheduler 提醒推送依設定執行（payment-reminders-management）。"""

    @pytest.mark.asyncio
    async def test_disabled_setting_sends_nothing(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, enabled=False)

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 0
        transport.assert_not_called()
        assert await _banner_kinds(db_session, bill.id) == []

    @pytest.mark.asyncio
    async def test_none_channel_behaves_as_disabled(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, channel=ReminderChannel.NONE)

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 0
        transport.assert_not_called()

    @pytest.mark.asyncio
    async def test_custom_days_before_replaces_defaults(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bank(db_session, "ESUN")
        five = await _seed_bill(db_session, due_date=today + timedelta(days=5))
        three = await _seed_bill(
            db_session, bank_code="ESUN", due_date=today + timedelta(days=3)
        )
        await _seed_setting(db_session, five, days_before=[5])
        await _seed_setting(db_session, three, days_before=[5])

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1
        reminder = (
            await db_session.execute(
                select(PaymentReminder).where(PaymentReminder.bill_id == five.id)
            )
        ).scalar_one()
        assert reminder.reminder_type == "5day"
        assert await _reminder_count(db_session, three.id) == 0

    @pytest.mark.asyncio
    async def test_due_day_reminder_with_zero_days_before(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today)
        await _seed_setting(db_session, bill, days_before=[0])

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1

    @pytest.mark.asyncio
    async def test_ui_banner_writes_banner_without_telegram(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, channel=ReminderChannel.UI_BANNER)

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        transport.assert_not_called()
        assert result["sent"] == 0
        assert result["banners"] == 1
        assert await _banner_kinds(db_session, bill.id) == ["3day"]
        assert await _reminder_count(db_session, bill.id) == 0

    @pytest.mark.asyncio
    async def test_both_channel_sends_telegram_and_writes_banner(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=1))
        await _seed_setting(db_session, bill, channel=ReminderChannel.BOTH)

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1
        assert result["banners"] == 1
        assert await _banner_kinds(db_session, bill.id) == ["1day"]

    @pytest.mark.asyncio
    async def test_both_channel_telegram_failure_still_writes_banner(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, channel=ReminderChannel.BOTH)

        transport = AsyncMock(side_effect=TelegramRejectedError("telegram down"))
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 0
        assert result["banners"] == 1
        assert await _banner_kinds(db_session, bill.id) == ["3day"]

    @pytest.mark.asyncio
    async def test_unconfigured_telegram_still_writes_banners(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, channel=ReminderChannel.UI_BANNER)

        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, None)
        )

        assert result["banners"] == 1
        assert await _banner_kinds(db_session, bill.id) == ["3day"]

    @pytest.mark.asyncio
    async def test_rerun_does_not_duplicate_banner(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_setting(db_session, bill, channel=ReminderChannel.UI_BANNER)

        outbox = Outbox(db_session, None)
        await send_payment_reminders(db_session, today=today, outbox=outbox)
        await send_payment_reminders(db_session, today=today, outbox=outbox)

        assert await _banner_kinds(db_session, bill.id) == ["3day"]

    @pytest.mark.asyncio
    async def test_estimated_due_date_widened_for_custom_days(
        self, db_session: AsyncSession
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(
            db_session,
            due_date=today + timedelta(days=7),
            due_date_estimated=True,
        )
        await _seed_setting(db_session, bill, days_before=[5])

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1

    @pytest.mark.asyncio
    async def test_corrupt_setting_skips_only_that_bill(
        self, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
    ) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        await _seed_bank(db_session, "ESUN")
        broken = await _seed_bill(db_session, due_date=today + timedelta(days=3))
        await _seed_bill(
            db_session, bank_code="ESUN", due_date=today + timedelta(days=3)
        )
        await _seed_setting(db_session, broken)
        await db_session.execute(
            update(ReminderSetting)
            .where(ReminderSetting.bill_id == broken.id)
            .values(channel="email")
        )
        await db_session.commit()
        db_session.expire_all()

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1
        assert f"#{broken.id}" in caplog.text

    @pytest.mark.asyncio
    async def test_overlapping_estimated_windows_send_one_reminder(
        self, db_session: AsyncSession
    ) -> None:
        """估算到期日同時落入多個提前天數的放寬窗時，只發最早的那則。"""
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(
            db_session,
            due_date=today + timedelta(days=4),
            due_date_estimated=True,
        )

        transport = AsyncMock(return_value=None)
        result = await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, transport)
        )

        assert result["sent"] == 1
        types = (
            (
                await db_session.execute(
                    select(PaymentReminder.reminder_type).where(
                        PaymentReminder.bill_id == bill.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert list(types) == ["3day"]

    @pytest.mark.asyncio
    async def test_run_purges_expired_banners(self, db_session: AsyncSession) -> None:
        today = date(2026, 3, 31)
        await _seed_bank(db_session)
        bill = await _seed_bill(db_session, due_date=today + timedelta(days=10))
        db_session.add(
            ReminderBanner(
                bill_id=bill.id,
                kind="3day",
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await db_session.commit()

        await send_payment_reminders(
            db_session, today=today, outbox=Outbox(db_session, None)
        )

        assert await _banner_kinds(db_session, bill.id) == []

    @pytest.mark.asyncio
    async def test_banner_refresh_keeps_first_created_at(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_bank(db_session)
        bill_id = (await _seed_bill(db_session, due_date=date(2026, 4, 3))).id
        first = datetime(2026, 3, 31, 1, tzinfo=UTC)
        later = first + timedelta(hours=20)

        await record_banner(
            db_session, bill_id, "3day", ttl=timedelta(days=1), now=first
        )
        await record_banner(
            db_session, bill_id, "3day", ttl=timedelta(days=1), now=later
        )

        db_session.expire_all()
        banner = (
            await db_session.execute(
                select(ReminderBanner).where(ReminderBanner.bill_id == bill_id)
            )
        ).scalar_one()
        assert banner.created_at.replace(tzinfo=UTC) == first
        assert banner.expires_at.replace(tzinfo=UTC) == later + timedelta(days=1)
