"""Parser 流程的 staging 資料存取層。

提供查詢待解析附件、更新附件狀態、建立 Bill/Transaction 記錄，以及
``write_parsed_statement``：解析完成後的查重、略過或強制重建與附件狀態更新。
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser.result import ParseResult, StatementWriteOutcome
from ccas.services.merchant_corrections import (
    correct_merchant,
    load_corrections,
    parsed_text_of,
)
from ccas.shared.filters import apply_pipeline_filters
from ccas.shared.payment_rows import classify_transaction
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    BankConfig,
    Bill,
    BillForeignBalance,
    PaymentReminder,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)

logger = logging.getLogger(__name__)
_edits_logger = logging.getLogger("ccas.parser.manual_edits")


async def fetch_parseable_attachments(
    session: AsyncSession,
    options: PipelineOptions | None = None,
) -> Sequence[StagedAttachment]:
    """查詢待解析附件，可依 options 篩選。

    正常模式僅查詢 ``decrypted``；force 模式額外包含
    ``parsed``、``parse_failed``、``parse_skipped``，允許重新解析。

    Args:
        session: 非同步 DB Session。
        options: Pipeline 選項（bank_code / date range / force 篩選）。

    Returns:
        待解析的 StagedAttachment 記錄清單。
    """
    force = options.force if options else False
    if force:
        stmt = select(StagedAttachment).where(
            StagedAttachment.status.in_(
                [
                    StagedAttachmentStatus.DECRYPTED,
                    StagedAttachmentStatus.PARSED,
                    StagedAttachmentStatus.PARSE_FAILED,
                    StagedAttachmentStatus.PARSE_SKIPPED,
                ]
            )
        )
    else:
        stmt = select(StagedAttachment).where(
            StagedAttachment.status == StagedAttachmentStatus.DECRYPTED
        )
    # force 也不處理使用者已忽略的附件；要重新處理須先還原。
    stmt = stmt.where(StagedAttachment.ignored_at.is_(None))
    stmt = apply_pipeline_filters(stmt, options)
    result = await session.execute(stmt)
    return result.scalars().all()


async def get_bank_config(session: AsyncSession, bank_code: str) -> BankConfig | None:
    """依 bank_code 取得銀行設定。

    Args:
        session: 非同步 DB Session。
        bank_code: 銀行代碼。

    Returns:
        BankConfig 記錄，不存在則回傳 None。
    """
    stmt = select(BankConfig).where(BankConfig.bank_code == bank_code)
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def _get_existing_bill(
    session: AsyncSession, bank_code: str, billing_month: str
) -> Bill | None:
    """取得某銀行某月份的帳單；不存在時回傳 None。"""
    stmt = select(Bill).where(
        Bill.bank_code == bank_code,
        Bill.billing_month == billing_month,
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def _snapshot_sent_reminders(
    session: AsyncSession, bill_id: int
) -> list[tuple[str, datetime, datetime | None]]:
    """讀取帳單的通知與提醒紀錄（reminder_type、sent_at、delivery_claimed_at）。

    force 重建會刪除寄送紀錄，呼叫端以此快照寫回新帳單，避免重複通知
    （#283）。投遞中的認領（``delivery_claimed_at`` 非空）一併沿用：帳單 id
    不變，送出後會在寫回的列上確認；結果未確認的認領仍需人工查核。
    """
    rows = await session.execute(
        select(
            PaymentReminder.reminder_type,
            PaymentReminder.sent_at,
            PaymentReminder.delivery_claimed_at,
        ).where(PaymentReminder.bill_id == bill_id)
    )
    return [(kind, sent_at, claimed_at) for kind, sent_at, claimed_at in rows.all()]


async def _delete_existing_bill(session: AsyncSession, bill: Bill) -> None:
    """先清除沒有 FK cascade 的關聯資料，再刪除帳單與交易。"""
    for model in (
        BillForeignBalance,
        PaymentReminder,
        ReminderSetting,
        ReminderBanner,
    ):
        await session.execute(sa_delete(model).where(model.bill_id == bill.id))

    # Delete bill (cascade deletes transactions)
    await session.delete(bill)
    await session.flush()


async def _create_bill_and_transactions(
    session: AsyncSession,
    parse_result: ParseResult,
    file_path: str | None,
    *,
    bill_id: int | None = None,
    after_transaction_id: int | None = None,
) -> tuple[Bill, list[Transaction]]:
    """建立帳單，並依帳單順序回傳交易供重解析時配對。

    重建時 ``bill_id`` 沿用舊帳單的 id；``after_transaction_id`` 讓新交易的 id
    全部大於它。SQLite 會重用刪除的 id，舊頁面上的 id 會指到另一筆交易。重建結果沒有
    任何交易時不受此保護：之後新增的交易仍可能重用舊 id（ADR-0008）。
    """
    bill = Bill(
        id=bill_id,
        bank_code=parse_result.bank_code,
        billing_month=parse_result.billing_month,
        total_amount=parse_result.total_amount,
        min_payment=parse_result.min_payment,
        closing_date=parse_result.closing_date,
        due_date=parse_result.due_date,
        due_date_estimated=parse_result.due_date_estimated,
        # A bill with no due date owes nothing: it is settled from creation, so
        # it never enters an unpaid list or gets a payment reminder. Written on
        # every create, so a forced re-parse (delete + create) keeps it settled.
        is_paid=parse_result.due_date is None,
        file_path=file_path,
        parse_method=parse_result.parse_method,
        parse_confidence=parse_result.parse_confidence,
        needs_review=parse_result.needs_review,
        review_reasons=list(parse_result.review_reasons),
    )
    session.add(bill)
    await session.flush()

    for balance in parse_result.foreign_balances:
        session.add(
            BillForeignBalance(
                bill_id=bill.id,
                currency=balance.currency,
                total_amount=balance.total_amount,
                min_payment=balance.min_payment,
            )
        )

    # Quality checks and the statement balance check already ran on the parsed
    # text; from here on the stored merchant, and the kind decided from it, use
    # the user's merchant correction (ADR-0006). A forced re-parse deletes and
    # recreates the rows, so it re-applies the corrections stored by then.
    corrections = await load_corrections(session, parse_result.bank_code)
    transactions: list[Transaction] = []
    for item in parse_result.transactions:
        merchant, parsed_merchant = correct_merchant(corrections, item.merchant)
        txn = Transaction(
            bill_id=bill.id,
            trans_date=item.trans_date,
            posting_date=item.posting_date,
            merchant=merchant,
            parsed_merchant=parsed_merchant,
            amount=item.amount,
            kind=classify_transaction(parse_result.bank_code, merchant, item.amount),
            currency=item.currency,
            original_amount=item.original_amount,
            card_last4=item.card_last4,
            installment_current=item.installment_current,
            installment_total=item.installment_total,
        )
        transactions.append(txn)

    if after_transaction_id is not None:
        for txn_id, txn in enumerate(transactions, start=after_transaction_id + 1):
            txn.id = txn_id

    session.add_all(transactions)
    return bill, transactions


async def update_attachment_status(
    session: AsyncSession,
    attachment: StagedAttachment,
    *,
    status: StagedAttachmentStatus,
    error_reason: str | None = None,
) -> None:
    """更新附件的處理狀態。

    Args:
        session: 非同步 DB Session。
        attachment: 要更新的 StagedAttachment 記錄。
        status: 新狀態值（如 ``parsed``、``parse_failed``）。
        error_reason: 失敗原因（成功時傳入 None 以清除既有錯誤）。
    """
    attachment.status = status
    attachment.error_reason = error_reason
    await session.flush()


async def write_parsed_statement(
    session: AsyncSession,
    attachment: StagedAttachment,
    parse_result: ParseResult,
    *,
    file_path: str | None,
    force: bool,
) -> StatementWriteOutcome:
    """寫入一份已通過解析判定的帳單，並將帳單附件標為已解析。

    同銀行同帳單月份已有帳單時，非 force 略過，force 重建並還原可沿用的狀態。
    重建沿用帳單 id，新交易取得比以往都大的 id。
    所有路徑皆由附件狀態更新負責最後一次 flush。

    呼叫端必須在 ``ccas.storage.write_transaction`` 內呼叫（經
    ``attachment_write``），使用者的操作才不會被覆蓋。
    """
    existing = await _get_existing_bill(
        session, parse_result.bank_code, parse_result.billing_month
    )
    if existing is None:
        await _create_bill_and_transactions(session, parse_result, file_path)
        outcome = StatementWriteOutcome.CREATED
    else:
        same_statement = (
            existing.total_amount == parse_result.total_amount
            and existing.due_date == parse_result.due_date
        )
        # 同一附件的解析修正不警告，但仍須依金額與到期日判斷能否沿用狀態。
        same_attachment = (
            force and file_path is not None and existing.file_path == file_path
        )
        if not same_statement and not same_attachment:
            logger.warning(
                "同銀行同帳單月份出現不同帳單資料：bank=%s billing_month=%s "
                "existing_total=%s new_total=%s existing_due_date=%s new_due_date=%s",
                existing.bank_code,
                existing.billing_month,
                existing.total_amount,
                parse_result.total_amount,
                existing.due_date,
                parse_result.due_date,
            )
        if force:
            snapshot = await _BillRebuildSnapshot.capture(
                session, existing, same_statement=same_statement
            )
            bill_id = existing.id
            last_transaction_id = await session.scalar(select(func.max(Transaction.id)))
            await _delete_existing_bill(session, existing)
            bill, transactions = await _create_bill_and_transactions(
                session,
                parse_result,
                file_path,
                bill_id=bill_id,
                after_transaction_id=last_transaction_id,
            )
            snapshot.restore(session, bill, transactions)
            outcome = StatementWriteOutcome.REBUILT
        else:
            outcome = StatementWriteOutcome.SKIPPED

    await update_attachment_status(
        session, attachment, status=StagedAttachmentStatus.PARSED
    )
    return outcome


@dataclass(frozen=True)
class _ManualEdits:
    """What the user changed on one transaction."""

    category_override: str | None
    """The category of a manual category override; None when there is none."""
    note: str | None
    tags: tuple[str, ...]
    merchant_alias: str


@dataclass(frozen=True)
class _SnapshotRow:
    """One transaction of the bill about to be deleted, in statement order."""

    trans_date: date
    amount: int
    parsed_text: str
    edits: _ManualEdits | None
    """None when the user changed nothing on this transaction."""


@dataclass(frozen=True)
class _BillRebuildSnapshot:
    """提醒設定與交易編輯跨重建保留，已繳與投遞狀態僅同一帳單沿用。"""

    setting: tuple[bool, list[int], ReminderChannel] | None
    rows: list[_SnapshotRow]
    paid: bool
    notified: bool
    sent_reminders: list[tuple[str, datetime, datetime | None]]

    @classmethod
    async def capture(
        cls, session: AsyncSession, bill: Bill, *, same_statement: bool
    ) -> _BillRebuildSnapshot:
        setting = await session.get(ReminderSetting, bill.id)
        transactions = await session.scalars(
            select(Transaction)
            .where(Transaction.bill_id == bill.id)
            .order_by(Transaction.id)
        )
        # 未編輯的交易也要參與配對，避免同日同金額的相鄰交易拿到錯誤的編輯。
        return cls(
            setting=(
                setting.enabled,
                list(setting.days_before),
                ReminderChannel(setting.channel),
            )
            if setting is not None
            else None,
            rows=[
                _SnapshotRow(
                    txn.trans_date, txn.amount, _parsed_text(txn), _edits_of(txn)
                )
                for txn in transactions
            ],
            paid=same_statement and bill.is_paid,
            notified=same_statement and bill.is_notified,
            sent_reminders=await _snapshot_sent_reminders(session, bill.id)
            if same_statement
            else [],
        )

    def restore(
        self, session: AsyncSession, bill: Bill, transactions: Sequence[Transaction]
    ) -> None:
        if self.paid:
            bill.is_paid = True
        if self.notified:
            bill.is_notified = True
        session.add_all(
            PaymentReminder(
                bill_id=bill.id,
                reminder_type=kind,
                sent_at=sent_at,
                delivery_claimed_at=claimed_at,
            )
            for kind, sent_at, claimed_at in self.sent_reminders
        )
        if self.setting is not None:
            enabled, days_before, channel = self.setting
            session.add(
                ReminderSetting(
                    bill_id=bill.id,
                    enabled=enabled,
                    days_before=days_before,
                    channel=channel,
                )
            )
        _restore_edits(self.rows, transactions, bill)


def _parsed_text(txn: Transaction) -> str:
    return parsed_text_of(txn.merchant, txn.parsed_merchant)


def _edits_of(txn: Transaction) -> _ManualEdits | None:
    tags = tuple(txn.tags or ())
    if not (txn.manual_category_override or txn.note or tags or txn.merchant_alias):
        return None
    return _ManualEdits(
        category_override=txn.category if txn.manual_category_override else None,
        note=txn.note,
        tags=tags,
        merchant_alias=txn.merchant_alias,
    )


def _apply(edits: _ManualEdits, txn: Transaction) -> None:
    if edits.category_override is not None:
        txn.category = edits.category_override
        txn.manual_category_override = True
    txn.note = edits.note
    txn.tags = list(edits.tags)
    txn.merchant_alias = edits.merchant_alias


def _pair(
    old_rows: list[_SnapshotRow], new_rows: list[Transaction]
) -> list[tuple[_SnapshotRow, Transaction | None]]:
    """先配對相同解析商家文字，剩餘筆數相同才按帳單順序配對。"""
    unused = list(new_rows)
    paired: dict[int, Transaction] = {}
    for index, old in enumerate(old_rows):
        match = next((n for n in unused if _parsed_text(n) == old.parsed_text), None)
        if match is not None:
            paired[index] = match
            unused.remove(match)
    left = [index for index in range(len(old_rows)) if index not in paired]
    if len(left) == len(unused):
        paired.update(zip(left, unused, strict=True))
    return [(old, paired.get(index)) for index, old in enumerate(old_rows)]


def _pair_by(
    key: Callable[[date, int], Hashable],
    old_rows: Sequence[_SnapshotRow],
    new_rows: Sequence[Transaction],
) -> tuple[
    list[tuple[_SnapshotRow, Transaction]], list[_SnapshotRow], list[Transaction]
]:
    """Pair rows within equal keys; also return the rows left on each side."""
    old_groups: dict[Hashable, list[_SnapshotRow]] = defaultdict(list)
    for row in old_rows:
        old_groups[key(row.trans_date, row.amount)].append(row)
    new_groups: dict[Hashable, list[Transaction]] = defaultdict(list)
    for txn in new_rows:
        new_groups[key(txn.trans_date, txn.amount)].append(txn)

    pairs: list[tuple[_SnapshotRow, Transaction]] = []
    paired_old: set[int] = set()
    paired_new: set[int] = set()
    for group, rows in old_groups.items():
        for old, new in _pair(rows, new_groups.get(group, [])):
            if new is not None:
                pairs.append((old, new))
                paired_old.add(id(old))
                paired_new.add(id(new))
    return (
        pairs,
        [row for row in old_rows if id(row) not in paired_old],
        [txn for txn in new_rows if id(txn) not in paired_new],
    )


def _restore_edits(
    snapshot: Sequence[_SnapshotRow], transactions: Sequence[Transaction], bill: Bill
) -> None:
    """先依完整日期與金額配對，再對剩餘交易忽略年份重試一次（#286）。"""
    edited = sum(1 for row in snapshot if row.edits is not None)
    if edited == 0:
        return

    pairs, old_left, new_left = _pair_by(
        lambda day, amount: (day, amount),
        snapshot,
        transactions,
    )
    year_shifted, old_left, _ = _pair_by(
        lambda day, amount: (day.month, day.day, amount), old_left, new_left
    )
    for old, new in (*pairs, *year_shifted):
        if old.edits is not None:
            _apply(old.edits, new)
    dropped = sum(1 for row in old_left if row.edits is not None)
    if dropped:
        _edits_logger.warning(
            "force 重解析後有手動編輯對不到交易而未保留：bank=%s "
            "billing_month=%s dropped=%d edited=%d",
            bill.bank_code,
            bill.billing_month,
            dropped,
            edited,
        )
