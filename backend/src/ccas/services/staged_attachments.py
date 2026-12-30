"""Read-time attachment attention and user-controlled ignore marks."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import Bill, StagedAttachment
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)
RETRYABLE_STATUSES = frozenset(
    {
        "fetch_credentials_missing",
        "decrypt_failed",
        "failed",
        "parse_failed",
        "manual_review_needed",
    }
)
IGNORABLE_STATUSES = RETRYABLE_STATUSES | {"fetch_expired"}
SUPERSEDE_WINDOW = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class SupersedingBill:
    bill_id: int
    billing_month: str


@dataclass(frozen=True, slots=True)
class AttentionInfo:
    attention: Literal["active", "ignored", "superseded"] | None
    superseded_by: SupersedingBill | None
    outside_lookback: bool
    retryable: bool


class AttachmentsNotFoundError(Exception):
    def __init__(self, ids: Sequence[int]):
        self.ids = tuple(sorted(ids))
        super().__init__(self.ids)


class AttachmentsNotIgnorableError(Exception):
    def __init__(self, ids: Sequence[int]):
        self.ids = tuple(sorted(ids))
        super().__init__(self.ids)


def is_outside_lookback(
    message_date: datetime, *, lookback_days: int, today: date
) -> bool:
    return lookback_days > 0 and message_date.date() <= today - timedelta(
        days=lookback_days
    )


async def find_superseding_bills(
    session: AsyncSession, rows: Sequence[StagedAttachment]
) -> dict[int, SupersedingBill]:
    targets = [
        r
        for r in rows
        if r.source_type == "web_fetch"
        and r.staged_path is None
        and r.status in {"fetch_credentials_missing", "fetch_expired", "failed"}
    ]
    if not targets:
        return {}
    stmt = (
        select(
            StagedAttachment.bank_code,
            StagedAttachment.message_date,
            Bill.id,
            Bill.billing_month,
        )
        .join(
            Bill,
            and_(
                Bill.bank_code == StagedAttachment.bank_code,
                Bill.file_path == StagedAttachment.staged_path,
            ),
        )
        .where(
            StagedAttachment.status == "parsed",
            StagedAttachment.staged_path.is_not(None),
            StagedAttachment.bank_code.in_({r.bank_code for r in targets}),
        )
    )
    parsed = (await session.execute(stmt)).all()
    matches = {}
    for target in targets:
        sent = target.message_date.replace(tzinfo=None)
        candidates = {
            SupersedingBill(bid, month)
            for bank, dt, bid, month in parsed
            if bank == target.bank_code
            and abs(dt.replace(tzinfo=None) - sent) <= SUPERSEDE_WINDOW
        }
        if len(candidates) == 1:
            matches[target.id] = candidates.pop()
        elif candidates:
            logger.info(
                "被取代判定不明確，未判定：attachment_id=%d candidates=%d",
                target.id,
                len(candidates),
            )
    return matches


async def describe_attention(
    session: AsyncSession,
    rows: Sequence[StagedAttachment],
    *,
    lookback_days: int,
    today: date,
) -> dict[int, AttentionInfo]:
    matches = await find_superseding_bills(session, rows)
    result = {}
    for row in rows:
        bill = matches.get(row.id)
        attention = None
        if row.status in IGNORABLE_STATUSES:
            attention = (
                "ignored"
                if row.ignored_at is not None
                else "superseded"
                if bill
                else "active"
            )
        result[row.id] = AttentionInfo(
            attention,
            bill,
            is_outside_lookback(
                row.message_date, lookback_days=lookback_days, today=today
            ),
            row.status in RETRYABLE_STATUSES and row.ignored_at is None,
        )
    return result


async def set_ignored(
    session: AsyncSession, ids: Sequence[int], *, ignored: bool
) -> int:
    """忽略或還原帳單附件並提交；回傳實際變更筆數。"""
    keys = set(ids)
    async with write_transaction(session):
        rows = (
            await session.scalars(
                select(StagedAttachment).where(StagedAttachment.id.in_(keys))
            )
        ).all()
        missing = keys - {r.id for r in rows}
        if missing:
            raise AttachmentsNotFoundError(sorted(missing))
        if ignored:
            invalid = [r.id for r in rows if r.status not in IGNORABLE_STATUSES]
            if invalid:
                raise AttachmentsNotIgnorableError(invalid)
        stamp = datetime.now(UTC) if ignored else None
        changed = 0
        for row in rows:
            if (row.ignored_at is not None) != ignored:
                row.ignored_at = stamp
                changed += 1
    return changed
