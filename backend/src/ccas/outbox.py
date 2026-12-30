"""Persist notification claims before sending and confirm delivery afterwards."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.sql import ColumnElement

from ccas.messaging import TelegramRejectedError, send_message
from ccas.storage.models import Bill, BudgetAlert, PaymentReminder, StagedAttachment
from ccas.storage.write_transaction import write_transaction

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ccas.config import Settings

logger = logging.getLogger(__name__)

Transport = Callable[[str], Awaitable[object]]
"""送出一則文字訊息；失敗時拋出例外。"""


class DeliveryStatus(StrEnum):
    SENT = "sent"
    ALREADY_DELIVERED = "already_delivered"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"
    SKIPPED_UNCONFIGURED = "skipped_unconfigured"


@dataclass(frozen=True)
class DeliveryOutcome:
    status: DeliveryStatus
    error: Exception | None = None


class UnconfirmedClaimError(RuntimeError):
    """A prior attempt holds the event pending confirmation."""


class Claim(Protocol):
    """通知事件的認領紀錄（ledger adapter）。"""

    async def acquire(self, session: AsyncSession) -> bool:
        """取得發送權；``False`` 代表事件已投遞過（或無待發送內容）。"""
        ...

    async def release(self, session: AsyncSession) -> None:
        """發送失敗後釋放認領，讓下次執行重試。"""
        ...

    async def confirm(self, session: AsyncSession) -> None:
        """發送成功後確認投遞。"""
        ...


class Outbox:
    """以單一投遞規則發送通知事件；見模組說明。"""

    def __init__(self, session: AsyncSession, transport: Transport | None) -> None:
        self._session = session
        self._transport = transport

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        session: AsyncSession,
        *,
        transport: Transport | None = None,
    ) -> Outbox:
        """依設定建立；Token 或 chat id 缺一即為未設定（所有投遞皆略過）。"""
        token = settings.telegram_bot_token.get_secret_value()
        chat_id = settings.telegram_chat_id
        if not token or not chat_id:
            return cls(session, None)
        if transport is None:
            transport = _TelegramTransport(token, chat_id)
        return cls(session, transport)

    @property
    def configured(self) -> bool:
        return self._transport is not None

    async def deliver(self, claim: Claim, render: Callable[[], str]) -> DeliveryOutcome:
        """依投遞規則發送 ``claim`` 代表的事件；``render`` 僅在認領成功後呼叫。

        本方法不拋例外：認領、發送、釋放或確認的失敗都轉為投遞結果或記錄，
        呼叫端的批次不會因單一事件中斷。
        """
        if self._transport is None:
            return DeliveryOutcome(DeliveryStatus.SKIPPED_UNCONFIGURED)
        try:
            acquired = await claim.acquire(self._session)
        except UnconfirmedClaimError:
            return DeliveryOutcome(DeliveryStatus.UNCONFIRMED)
        except Exception as exc:
            # 尚未認領成功，無需釋放；清掉失敗的交易即可。
            await self._session.rollback()
            logger.exception("認領通知失敗: %r", claim)
            return DeliveryOutcome(DeliveryStatus.FAILED, exc)
        if not acquired:
            return DeliveryOutcome(DeliveryStatus.ALREADY_DELIVERED)
        try:
            message = render()
        except Exception as exc:
            await self._release(claim)
            return DeliveryOutcome(DeliveryStatus.FAILED, exc)
        try:
            await self._transport(message)
        except TelegramRejectedError as exc:
            await self._release(claim)
            return DeliveryOutcome(DeliveryStatus.FAILED, exc)
        except Exception:
            logger.warning("通知投遞結果未確認，需人工查核: %r", claim)
            return DeliveryOutcome(DeliveryStatus.UNCONFIRMED)
        try:
            await claim.confirm(self._session)
        except Exception:
            await self._session.rollback()
            logger.error("通知送出後確認提交失敗，需人工查核: %r", claim)
            return DeliveryOutcome(DeliveryStatus.UNCONFIRMED)
        return DeliveryOutcome(DeliveryStatus.SENT)

    async def _release(self, claim: Claim) -> None:
        try:
            await claim.release(self._session)
        except Exception:
            await self._session.rollback()
            logger.exception(
                "釋放通知認領失敗，該事件將不會自動重送，需人工確認: %r", claim
            )


@dataclass(frozen=True)
class _TelegramTransport:
    """綁定 token / chat id 的 Telegram transport（只保留必要欄位）。"""

    token: str = field(repr=False)
    chat_id: str

    async def __call__(self, text: str) -> object:
        return await send_message(
            self.token, self.chat_id, text, require_confirmation=True
        )


@dataclass(frozen=True)
class PaymentReminderClaim:
    """以 ``payment_reminders`` (bill_id, reminder_type) 唯一鍵認領。

    ``require_unpaid`` 供排程付款提醒使用：判定之後帳單可能已繳或已刪除，
    認領前在寫入交易內再查一次，不符即不認領。
    """

    bill_id: int
    reminder_type: str
    require_unpaid: bool = False

    async def acquire(self, session: AsyncSession) -> bool:
        if not self.require_unpaid:
            return await self._insert(session)
        async with write_transaction(session):
            is_paid = await session.scalar(
                select(Bill.is_paid).where(Bill.id == self.bill_id)
            )
            if is_paid is not False:
                return False
            claimed = await self._insert_row(session)
            pending = None if claimed else await self._pending(session)
        if pending is not None:
            raise UnconfirmedClaimError
        return claimed

    async def _insert(self, session: AsyncSession) -> bool:
        claimed = await self._insert_row(session)
        pending = None if claimed else await self._pending(session)
        await session.commit()
        if pending is not None:
            raise UnconfirmedClaimError
        return claimed

    async def _pending(self, session: AsyncSession) -> datetime | None:
        return await session.scalar(
            select(PaymentReminder.delivery_claimed_at).where(*self._key())
        )

    async def _insert_row(self, session: AsyncSession) -> bool:
        stmt = (
            sqlite_insert(PaymentReminder)
            .values(
                bill_id=self.bill_id,
                reminder_type=self.reminder_type,
                delivery_claimed_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=["bill_id", "reminder_type"])
        )
        result = cast(CursorResult[Any], await session.execute(stmt))
        return bool(result.rowcount)

    def _key(self) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
        return (
            PaymentReminder.bill_id == self.bill_id,
            PaymentReminder.reminder_type == self.reminder_type,
        )

    async def release(self, session: AsyncSession) -> None:
        await session.execute(
            delete(PaymentReminder).where(
                PaymentReminder.bill_id == self.bill_id,
                PaymentReminder.reminder_type == self.reminder_type,
            )
        )
        await session.commit()

    async def confirm(self, session: AsyncSession) -> None:
        async with write_transaction(session):
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(PaymentReminder)
                    .where(*self._key())
                    .values(delivery_claimed_at=None, sent_at=datetime.now(UTC))
                ),
            )
            # No claim row left: a re-parse replaced the statement while it was
            # being sent, so the bill under this id has not been announced.
            if self.reminder_type == "new_bill" and result.rowcount:
                await session.execute(
                    update(Bill).where(Bill.id == self.bill_id).values(is_notified=True)
                )


@dataclass
class BudgetAlertsClaim:
    """Claim each still-eligible budget alert in the aggregate."""

    alerts: Sequence[BudgetAlert] = field(repr=False)
    claimed_ids: list[int] = field(default_factory=list)

    async def acquire(self, session: AsyncSession) -> bool:
        ids = [alert.id for alert in self.alerts]
        result = await session.execute(
            update(BudgetAlert)
            .where(
                BudgetAlert.id.in_(ids),
                BudgetAlert.notified.is_(False),
                BudgetAlert.delivery_claimed_at.is_(None),
            )
            .values(delivery_claimed_at=datetime.now(UTC))
            .returning(BudgetAlert.id)
        )
        self.claimed_ids = sorted(result.scalars().all())
        pending = None
        if not self.claimed_ids:
            pending = await session.scalar(
                select(BudgetAlert.id)
                .where(
                    BudgetAlert.id.in_(ids),
                    BudgetAlert.delivery_claimed_at.is_not(None),
                )
                .limit(1)
            )
        await session.commit()
        if pending is not None:
            raise UnconfirmedClaimError
        return bool(self.claimed_ids)

    async def release(self, session: AsyncSession) -> None:
        await session.execute(
            update(BudgetAlert)
            .where(BudgetAlert.id.in_(self.claimed_ids))
            .values(delivery_claimed_at=None)
        )
        await session.commit()

    async def confirm(self, session: AsyncSession) -> None:
        await session.execute(
            update(BudgetAlert)
            .where(BudgetAlert.id.in_(self.claimed_ids))
            .values(notified=True, delivery_claimed_at=None)
        )
        await session.commit()


@dataclass
class ParseFailureClaim:
    """以 ``staged_attachments.failure_notified_at`` 認領解析失敗的帳單附件。

    ``acquire`` 以原子條件更新只認領尚未通知的附件，實際認領到的 id 存於
    ``claimed_ids``，供 render 只列出本次負責的附件。
    """

    attachment_ids: Sequence[int]
    claimed_ids: list[int] = field(default_factory=list)

    async def acquire(self, session: AsyncSession) -> bool:
        if not self.attachment_ids:
            return False
        stmt = (
            update(StagedAttachment)
            .where(
                StagedAttachment.id.in_(self.attachment_ids),
                StagedAttachment.failure_notified_at.is_(None),
                StagedAttachment.failure_delivery_claimed_at.is_(None),
                StagedAttachment.ignored_at.is_(None),
            )
            .values(failure_delivery_claimed_at=datetime.now(UTC))
            .returning(StagedAttachment.id)
            .execution_options(synchronize_session=False)
        )
        async with write_transaction(session):
            result = await session.execute(stmt)
            self.claimed_ids = sorted(result.scalars().all())
            pending = None
            if not self.claimed_ids:
                pending = await session.scalar(
                    select(StagedAttachment.id)
                    .where(
                        StagedAttachment.id.in_(self.attachment_ids),
                        StagedAttachment.failure_delivery_claimed_at.is_not(None),
                    )
                    .limit(1)
                )
        if pending is not None:
            raise UnconfirmedClaimError
        return bool(self.claimed_ids)

    async def release(self, session: AsyncSession) -> None:
        if not self.claimed_ids:
            return
        async with write_transaction(session):
            await session.execute(
                update(StagedAttachment)
                .where(StagedAttachment.id.in_(self.claimed_ids))
                .values(failure_delivery_claimed_at=None)
                .execution_options(synchronize_session=False)
            )

    async def confirm(self, session: AsyncSession) -> None:
        async with write_transaction(session):
            await session.execute(
                update(StagedAttachment)
                .where(StagedAttachment.id.in_(self.claimed_ids))
                .values(
                    failure_delivery_claimed_at=None,
                    failure_notified_at=datetime.now(UTC),
                )
            )
