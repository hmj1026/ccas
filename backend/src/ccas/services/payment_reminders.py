"""付款提醒模組：有效設定、到期提醒判定與 dashboard 橫幅。

設定頁（``reminder_settings``）與每日排程共用這裡的判定：

- 沒有設定列的帳單採預設值（啟用、提前 3 天與 1 天、Telegram）。
- ``channel="none"`` 等同停用。
- 每個提前天數 ``d`` 對應提醒事件 ``f"{d}day"``；``3day`` / ``1day`` 與既有
  ``payment_reminders`` 去重紀錄相容。
- 估算到期日（``due_date_estimated``）以 ``[today+d, today+d+N]`` 放寬比對，
  避免高估的截止日造成提醒過晚。

Telegram 投遞仍由 :mod:`ccas.outbox` 負責；本模組只決定「哪些提醒到期、
走哪些管道」，以及橫幅的寫入與讀取。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ccas.messaging import render_due_reminder
from ccas.shared.currency import ForeignCurrencyBalance
from ccas.storage.models import Bill, ReminderBanner, ReminderChannel, ReminderSetting
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)

DEFAULT_DAYS_BEFORE: tuple[int, ...] = (3, 1)
DEFAULT_CHANNEL = ReminderChannel.TELEGRAM
MAX_DAYS_BEFORE = 30

# 估算到期日（CTBC 兩頁帳單 day-28 fallback）放寬比對窗（天）。
ESTIMATED_DUE_WIDEN_DAYS = 3

SCHEDULED_BANNER_TTL = timedelta(days=1)
TEST_BANNER_TTL = timedelta(minutes=10)
TEST_BANNER_KIND = "test"

_TELEGRAM_CHANNELS = frozenset({ReminderChannel.TELEGRAM, ReminderChannel.BOTH})
_BANNER_CHANNELS = frozenset({ReminderChannel.UI_BANNER, ReminderChannel.BOTH})


@dataclass(frozen=True)
class EffectiveSetting:
    """套用預設值後的單張帳單提醒設定。"""

    enabled: bool
    days_before: tuple[int, ...]
    channel: ReminderChannel

    @property
    def active(self) -> bool:
        return self.enabled and self.channel is not ReminderChannel.NONE

    @property
    def sends_telegram(self) -> bool:
        return self.active and self.channel in _TELEGRAM_CHANNELS

    @property
    def writes_banner(self) -> bool:
        return self.active and self.channel in _BANNER_CHANNELS


def effective_setting(row: ReminderSetting | None) -> EffectiveSetting:
    """設定列 → 有效設定；``None`` 時套用預設值。"""
    if row is None:
        return EffectiveSetting(True, DEFAULT_DAYS_BEFORE, DEFAULT_CHANNEL)
    return EffectiveSetting(
        enabled=row.enabled,
        days_before=tuple(dict.fromkeys(row.days_before)),
        channel=ReminderChannel(row.channel),
    )


@dataclass(frozen=True)
class DueReminder:
    """今日應發出的一則付款提醒事件。"""

    bill_id: int
    bank_code: str
    total_amount: int
    due_date: date
    days_before: int
    setting: EffectiveSetting
    foreign_balances: tuple[ForeignCurrencyBalance, ...] = ()

    @property
    def reminder_type(self) -> str:
        return f"{self.days_before}day"


def _matches(bill: Bill, target: date) -> bool:
    due_date = bill.due_date
    if due_date is None:
        return False
    if due_date == target:
        return True
    return bool(bill.due_date_estimated) and (
        target <= due_date <= target + timedelta(days=ESTIMATED_DUE_WIDEN_DAYS)
    )


@dataclass(frozen=True)
class DuePlan:
    """一次排程的判定結果：到期提醒與因設定停用而略過的帳單。"""

    reminders: list[DueReminder]
    disabled_bill_ids: list[int]


async def load_bill_for_reminder(session: AsyncSession, bill_id: int) -> Bill | None:
    stmt = (
        select(Bill)
        .options(selectinload(Bill.foreign_balances))
        .where(Bill.id == bill_id)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


def build_due_reminder(
    bill: Bill,
    days_before: int,
    *,
    setting: EffectiveSetting | None = None,
) -> DueReminder:
    if bill.due_date is None:
        raise ValueError(f"帳單 #{bill.id} 無需繳款，沒有付款提醒")
    if setting is None:
        setting = effective_setting(None)
    foreign_balances = tuple(
        ForeignCurrencyBalance(
            currency=fb.currency,
            total_amount=fb.total_amount,
            min_payment=fb.min_payment,
        )
        for fb in bill.foreign_balances
    )
    return DueReminder(
        bill_id=bill.id,
        bank_code=bill.bank_code,
        total_amount=bill.total_amount,
        due_date=bill.due_date,
        days_before=days_before,
        setting=setting,
        foreign_balances=foreign_balances,
    )


def render_reminder_message(
    reminder: DueReminder, bank_name: str, *, is_test: bool = False
) -> str:
    message = render_due_reminder(
        bank_name,
        reminder.total_amount,
        reminder.due_date,
        reminder.bill_id,
        reminder.days_before,
        foreign_balances=reminder.foreign_balances,
    )
    return f"[測試] {message}" if is_test else message


async def plan_due_reminders(session: AsyncSession, today: date) -> DuePlan:
    """依各帳單有效設定，列出今日到期的提醒事件。

    一次查詢未繳且到期日落在 ``[today, today+MAX_DAYS_BEFORE+N]`` 的帳單與其
    設定列，於 Python 端逐一比對提前天數。
    """
    horizon = today + timedelta(days=MAX_DAYS_BEFORE + ESTIMATED_DUE_WIDEN_DAYS)
    stmt = (
        select(Bill, ReminderSetting)
        .options(selectinload(Bill.foreign_balances))
        .outerjoin(ReminderSetting, ReminderSetting.bill_id == Bill.id)
        .where(
            Bill.is_paid.is_(False),
            Bill.due_date >= today,
            Bill.due_date <= horizon,
        )
        .order_by(Bill.due_date, Bill.bank_code, Bill.id)
    )
    reminders: list[DueReminder] = []
    disabled: list[int] = []
    for bill, row in (await session.execute(stmt)).all():
        try:
            setting = effective_setting(row)
        except ValueError:
            # 單筆損壞的設定不阻斷其他帳單的提醒。
            logger.exception("帳單 #%d 的付款提醒設定無效，略過", bill.id)
            continue
        hits = [
            d for d in setting.days_before if _matches(bill, today + timedelta(days=d))
        ]
        if not hits:
            continue
        # 估算到期日的放寬窗可能同時命中多個提前天數；一次只發最早（天數最大）
        # 的那則，較晚的提醒等到期日更近、前一個窗不再命中時才發。
        hits = [max(hits)]
        if not setting.active:
            disabled.append(bill.id)
            continue
        reminders.extend(build_due_reminder(bill, d, setting=setting) for d in hits)
    return DuePlan(reminders, disabled)


async def record_banner(
    session: AsyncSession,
    bill_id: int,
    kind: str,
    *,
    ttl: timedelta,
    now: datetime | None = None,
    require_unpaid: bool = False,
) -> bool:
    """寫入（或延長）一筆橫幅並提交；``(bill_id, kind)`` 唯一。

    ``require_unpaid`` 供排程提醒使用：在寫入交易內確認帳單仍存在且未繳，
    否則不寫入並回傳 ``False``。
    """
    if not require_unpaid:
        await _upsert_banner(session, bill_id, kind, ttl=ttl, now=now)
        await session.commit()
        return True
    async with write_transaction(session):
        is_paid = await session.scalar(select(Bill.is_paid).where(Bill.id == bill_id))
        if is_paid is not False:
            return False
        await _upsert_banner(session, bill_id, kind, ttl=ttl, now=now)
    return True


async def _upsert_banner(
    session: AsyncSession,
    bill_id: int,
    kind: str,
    *,
    ttl: timedelta,
    now: datetime | None,
) -> None:
    now = now or datetime.now(UTC)
    expires_at = now + ttl
    stmt = (
        sqlite_insert(ReminderBanner)
        .values(bill_id=bill_id, kind=kind, created_at=now, expires_at=expires_at)
        .on_conflict_do_update(
            index_elements=["bill_id", "kind"],
            # created_at 保留首次顯示時間，只延長到期時間。
            set_={"expires_at": expires_at},
        )
    )
    await session.execute(stmt)


async def purge_expired_banners(
    session: AsyncSession, now: datetime | None = None
) -> int:
    """刪除已過期的橫幅並提交，回傳刪除筆數。"""
    now = now or datetime.now(UTC)
    result = await session.execute(
        delete(ReminderBanner).where(ReminderBanner.expires_at <= now)
    )
    await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)


@dataclass(frozen=True)
class ActiveBanner:
    """dashboard 應顯示的付款提醒橫幅。"""

    bill_id: int
    bank_code: str
    total_amount: int
    due_date: date
    kind: str

    @property
    def is_test(self) -> bool:
        return self.kind == TEST_BANNER_KIND

    @property
    def days_before(self) -> int | None:
        """``"3day"`` → 3；測試橫幅或無法辨識的 kind 回 ``None``。"""
        if self.kind.endswith("day") and self.kind[:-3].isdigit():
            return int(self.kind[:-3])
        return None


async def active_banners(
    session: AsyncSession, now: datetime | None = None
) -> Sequence[ActiveBanner]:
    """未過期且帳單未繳的橫幅，依到期日排序。"""
    now = now or datetime.now(UTC)
    stmt = (
        select(
            ReminderBanner.bill_id,
            Bill.bank_code,
            Bill.total_amount,
            Bill.due_date,
            ReminderBanner.kind,
        )
        .join(Bill, Bill.id == ReminderBanner.bill_id)
        .where(ReminderBanner.expires_at > now, Bill.is_paid.is_(False))
        .order_by(Bill.due_date, Bill.bank_code, ReminderBanner.kind)
    )
    return [
        ActiveBanner(bill_id, bank_code, total, due, kind)
        for bill_id, bank_code, total, due, kind in (await session.execute(stmt)).all()
        # Unpaid bills always have a due date (ADR-0005); narrows the nullable column.
        if due is not None
    ]
