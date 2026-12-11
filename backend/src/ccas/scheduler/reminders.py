"""付款提醒排程工作。

依各帳單的提醒設定（:mod:`ccas.services.payment_reminders`）決定今日到期的
提醒事件與管道：Telegram 透過 :class:`ccas.outbox.Outbox` 以 (bill_id,
reminder_type) 唯一鍵防止重複發送；dashboard 橫幅寫入 ``reminder_banners``。
兩個管道互不阻斷。
"""

import logging
from datetime import date
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import get_settings
from ccas.messaging import render_due_reminder
from ccas.outbox import DeliveryStatus, Outbox, PaymentReminderClaim
from ccas.services.payment_reminders import (
    SCHEDULED_BANNER_TTL,
    DueReminder,
    plan_due_reminders,
    purge_expired_banners,
    record_banner,
)
from ccas.storage.queries import fetch_bank_names

logger = logging.getLogger(__name__)


async def send_payment_reminders(
    session: AsyncSession,
    *,
    today: date | None = None,
    outbox: Outbox | None = None,
) -> dict[str, int]:
    """執行每日付款提醒：依設定發送 Telegram 與寫入 dashboard 橫幅。

    投遞規則（先認領、失敗釋放、未設定不認領）由 :class:`ccas.outbox.Outbox`
    負責。Telegram 未設定時只略過 Telegram，橫幅照常寫入。

    Args:
        session: 非同步 DB Session。
        today: 基準日（預設為今天）。
        outbox: 通知投遞（測試注入用）；``None`` 時依設定建立。

    Returns:
        ``{"sent": N, "skipped": M, "banners": K}`` 統計。
    """
    if today is None:
        today = date.today()
    if outbox is None:
        outbox = Outbox.from_settings(get_settings(), session)

    try:
        await purge_expired_banners(session)
    except Exception:
        # 清理失敗不影響今日提醒；過期橫幅讀取時本來就會被過濾。
        await session.rollback()
        logger.exception("Failed to purge expired reminder banners")

    plan = await plan_due_reminders(session, today)
    for bill_id in plan.disabled_bill_ids:
        logger.info("付款提醒已停用，跳過帳單 #%d", bill_id)

    if not outbox.configured and any(r.setting.sends_telegram for r in plan.reminders):
        logger.info(
            "TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 未設定，略過 Telegram 付款提醒"
        )

    bank_names = await fetch_bank_names(session)
    stats = {"sent": 0, "skipped": 0, "banners": 0}

    for reminder in plan.reminders:
        bank_name = bank_names.get(reminder.bank_code, reminder.bank_code)
        if reminder.setting.sends_telegram and outbox.configured:
            await _deliver_telegram(outbox, reminder, bank_name, stats)
        if reminder.setting.writes_banner:
            await _write_banner(session, reminder, stats)

    return stats


async def _deliver_telegram(
    outbox: Outbox, reminder: DueReminder, bank_name: str, stats: dict[str, int]
) -> None:
    render = partial(
        render_due_reminder,
        bank_name,
        reminder.total_amount,
        reminder.due_date,
        reminder.bill_id,
        reminder.days_before,
        foreign_balances=reminder.foreign_balances,
    )
    outcome = await outbox.deliver(
        PaymentReminderClaim(reminder.bill_id, reminder.reminder_type), render
    )
    match outcome.status:
        case DeliveryStatus.SENT:
            stats["sent"] += 1
            logger.info(
                "Sent %s reminder for bill #%d (%s)",
                reminder.reminder_type,
                reminder.bill_id,
                bank_name,
            )
        case DeliveryStatus.ALREADY_DELIVERED:
            stats["skipped"] += 1
        case DeliveryStatus.FAILED | DeliveryStatus.UNCONFIRMED:
            logger.error(
                "Failed to send %s reminder for bill #%d: %s",
                reminder.reminder_type,
                reminder.bill_id,
                outcome.error,
            )
        case DeliveryStatus.SKIPPED_UNCONFIGURED:
            pass  # 呼叫前已確認 outbox.configured。


async def _write_banner(
    session: AsyncSession, reminder: DueReminder, stats: dict[str, int]
) -> None:
    try:
        await record_banner(
            session,
            reminder.bill_id,
            reminder.reminder_type,
            ttl=SCHEDULED_BANNER_TTL,
        )
    except Exception:
        # 橫幅失敗不阻斷其他帳單或 Telegram；清掉失敗交易並記錄。
        await session.rollback()
        logger.exception(
            "Failed to write %s reminder banner for bill #%d",
            reminder.reminder_type,
            reminder.bill_id,
        )
        return
    stats["banners"] += 1
