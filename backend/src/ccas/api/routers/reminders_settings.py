"""Payment reminder settings API（bills-management-and-insights §5）。

CRUD for ``reminder_settings`` 表 + 即時測試推送：

- ``GET /api/reminders/settings``：列出所有未付帳單與其設定（無 row → 預設值）
- ``PUT /api/reminders/{bill_id}/settings``：partial update；upsert 一筆 row
- ``POST /api/reminders/{bill_id}/test``：依 channel 立即推送一次測試訊息或
  寫入 10 分鐘的測試橫幅

預設值與 channel 語意由 :mod:`ccas.services.payment_reminders` 定義，與每日
排程共用。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import cast, get_args

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    ReminderChannelLiteral,
    ReminderSettingItem,
    ReminderSettingUpdateRequest,
    ReminderTestResult,
)
from ccas.config import get_settings
from ccas.messaging import send_message
from ccas.services.payment_reminders import (
    DEFAULT_CHANNEL,
    DEFAULT_DAYS_BEFORE,
    MAX_DAYS_BEFORE,
    TEST_BANNER_KIND,
    TEST_BANNER_TTL,
    build_due_reminder,
    load_bill_for_reminder,
    record_banner,
    render_reminder_message,
)
from ccas.storage.database import get_db_session
from ccas.storage.models import (
    Bill,
    ReminderChannel,
    ReminderSetting,
)
from ccas.storage.queries import fetch_bank_names
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reminders", tags=["reminders"])


# Add validator at request schema level via subclass — keep API import minimal.
class _ValidatedUpdate(ReminderSettingUpdateRequest):
    @field_validator("days_before")
    @classmethod
    def _validate_days(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return None
        if not all(isinstance(d, int) and 0 <= d <= MAX_DAYS_BEFORE for d in v):
            raise ValueError(
                f"days_before 必須為 0 到 {MAX_DAYS_BEFORE} 之間的非負整數"
            )
        return v


def _channel_str(channel: ReminderChannel | str) -> ReminderChannelLiteral:
    """Normalise enum / DB string back to API literal; fail fast on unknown."""
    val = channel.value if isinstance(channel, ReminderChannel) else str(channel)
    if val not in get_args(ReminderChannelLiteral):
        # HTTPException (not ValueError): an unknown DB value must surface as
        # a clean 500 through FastAPI, not an unhandled exception traceback.
        raise HTTPException(
            status_code=500, detail=f"DB contains unknown reminder channel: {val!r}"
        )
    return cast(ReminderChannelLiteral, val)


@router.get("/settings", response_model=ApiResponse[list[ReminderSettingItem]])
async def list_reminder_settings(
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[ReminderSettingItem]]:
    """列出所有未付帳單與其提醒設定（無 row 時回預設值）。"""
    bank_names = await fetch_bank_names(session)

    stmt = (
        select(Bill, ReminderSetting)
        .outerjoin(ReminderSetting, ReminderSetting.bill_id == Bill.id)
        .where(Bill.is_paid.is_(False), Bill.due_date.is_not(None))
        .order_by(Bill.due_date.asc(), Bill.bank_code)
    )
    rows = (await session.execute(stmt)).all()

    items: list[ReminderSettingItem] = []
    for bill, setting in rows:
        if bill.due_date is None:  # excluded by the query; narrows the type
            continue
        if setting is not None:
            items.append(
                ReminderSettingItem(
                    bill_id=bill.id,
                    bank_code=bill.bank_code,
                    bank_name=bank_names.get(bill.bank_code),
                    billing_month=bill.billing_month,
                    due_date=bill.due_date,
                    is_paid=bill.is_paid,
                    enabled=setting.enabled,
                    days_before=list(setting.days_before),
                    channel=_channel_str(setting.channel),
                    has_setting=True,
                )
            )
        else:
            items.append(
                ReminderSettingItem(
                    bill_id=bill.id,
                    bank_code=bill.bank_code,
                    bank_name=bank_names.get(bill.bank_code),
                    billing_month=bill.billing_month,
                    due_date=bill.due_date,
                    is_paid=bill.is_paid,
                    enabled=True,
                    days_before=list(DEFAULT_DAYS_BEFORE),
                    channel=_channel_str(DEFAULT_CHANNEL),
                    has_setting=False,
                )
            )

    return ApiResponse(data=items)


async def _get_remindable_bill(
    session: AsyncSession, bill_id: int
) -> tuple[Bill, date]:
    """Load a bill that can have a payment reminder, with its due date.

    404 when the bill does not exist; 409 when it has no due date (the bank
    marked it 無需繳款), because nothing falls due and no reminder applies.
    """
    bill = await load_bill_for_reminder(session, bill_id)
    if bill is None:
        raise HTTPException(status_code=404, detail=f"找不到帳單 #{bill_id}")
    if bill.due_date is None:
        raise HTTPException(
            status_code=409, detail=f"帳單 #{bill_id} 無需繳款，沒有付款提醒"
        )
    return bill, bill.due_date


@router.put(
    "/{bill_id}/settings",
    response_model=ApiResponse[ReminderSettingItem],
)
async def update_reminder_setting(
    bill_id: int,
    body: _ValidatedUpdate,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[ReminderSettingItem]:
    """Upsert reminder setting for the given bill。"""
    async with write_transaction(session):
        bill, due_date = await _get_remindable_bill(session, bill_id)

        setting = await session.get(ReminderSetting, bill_id)
        if setting is None:
            setting = ReminderSetting(
                bill_id=bill_id,
                enabled=body.enabled if body.enabled is not None else True,
                days_before=body.days_before
                if body.days_before is not None
                else list(DEFAULT_DAYS_BEFORE),
                channel=ReminderChannel(body.channel)
                if body.channel is not None
                else DEFAULT_CHANNEL,
            )
            session.add(setting)
        else:
            if body.enabled is not None:
                setting.enabled = body.enabled
            if body.days_before is not None:
                setting.days_before = body.days_before
            if body.channel is not None:
                setting.channel = ReminderChannel(body.channel)

    await session.refresh(setting)

    bank_names = await fetch_bank_names(session)
    return ApiResponse(
        data=ReminderSettingItem(
            bill_id=bill.id,
            bank_code=bill.bank_code,
            bank_name=bank_names.get(bill.bank_code),
            billing_month=bill.billing_month,
            due_date=due_date,
            is_paid=bill.is_paid,
            enabled=setting.enabled,
            days_before=list(setting.days_before),
            channel=_channel_str(setting.channel),
            has_setting=True,
        )
    )


@router.post(
    "/{bill_id}/test",
    response_model=ApiResponse[ReminderTestResult],
)
async def push_reminder_test(
    bill_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[ReminderTestResult]:
    """立即推送一次測試提醒。

    ``telegram`` / ``both`` 直接送出 Telegram 測試訊息（不認領、不去重）；
    ``ui_banner`` / ``both`` 寫入 10 分鐘的測試橫幅；``none`` 不做任何事。
    settings 不存在時走預設管道。
    """
    bill, _due_date = await _get_remindable_bill(session, bill_id)
    setting = await session.get(ReminderSetting, bill_id)
    channel_str = _channel_str(setting.channel if setting else DEFAULT_CHANNEL)
    channel = ReminderChannel(channel_str)

    if channel is ReminderChannel.NONE:
        return ApiResponse(
            data=ReminderTestResult(
                sent=False, channel=channel_str, detail="此帳單的付款提醒已停用"
            )
        )

    details: list[str] = []
    sent = False
    if channel in (ReminderChannel.UI_BANNER, ReminderChannel.BOTH):
        if bill.is_paid:
            # 總覽頁不顯示已繳帳單的橫幅，寫入也看不到。
            details.append("帳單已繳，總覽頁不顯示橫幅")
        else:
            await record_banner(session, bill.id, TEST_BANNER_KIND, ttl=TEST_BANNER_TTL)
            sent = True
            details.append("已寫入 10 分鐘測試橫幅")
    if channel in (ReminderChannel.TELEGRAM, ReminderChannel.BOTH):
        ok, detail = await _push_test_telegram(session, bill)
        sent = sent or ok
        details.append(detail)

    return ApiResponse(
        data=ReminderTestResult(
            sent=sent, channel=channel_str, detail="；".join(details)
        )
    )


async def _push_test_telegram(session: AsyncSession, bill: Bill) -> tuple[bool, str]:
    settings = get_settings()
    if (
        not settings.telegram_bot_token.get_secret_value()
        or not settings.telegram_chat_id
    ):
        return False, "TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 未設定"

    bank_names = await fetch_bank_names(session)
    bank_name = bank_names.get(bill.bank_code, bill.bank_code)
    try:
        reminder = build_due_reminder(bill, 3)
        text = render_reminder_message(reminder, bank_name, is_test=True)
        await send_message(
            settings.telegram_bot_token.get_secret_value(),
            settings.telegram_chat_id,
            text,
        )
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Test reminder push failed: Telegram API status=%d",
            exc.response.status_code,
        )
        return False, f"推播失敗（Telegram API 回應 {exc.response.status_code}）"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Test reminder push failed (%s): %s", type(exc).__name__, exc)
        return False, "推播失敗，請稍後再試或檢查 Telegram 設定"
    return True, "已送出 Telegram 測試訊息"
