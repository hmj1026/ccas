"""Parser 流程的 staging 資料存取層。

提供查詢待解析附件、更新附件狀態、建立 Bill/Transaction 記錄，以及
``write_parsed_statement``：解析完成後的查重、略過或強制重建與附件狀態更新。
"""

import logging
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser.manual_edits import restore_edits, snapshot_bill
from ccas.parser.merchant_corrections import correct_merchant, load_corrections
from ccas.parser.result import ParseResult, StatementWriteOutcome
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


async def check_bill_exists(
    session: AsyncSession, bank_code: str, billing_month: str
) -> bool:
    """檢查某銀行某月份的帳單是否已存在。

    Args:
        session: 非同步 DB Session。
        bank_code: 銀行代碼。
        billing_month: 帳單月份（如 "2026-03"）。

    Returns:
        True 表示帳單已存在。
    """
    return await get_existing_bill(session, bank_code, billing_month) is not None


async def get_existing_bill(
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
) -> list[tuple[str, datetime]]:
    """讀取帳單已確認送出的通知與提醒（reminder_type、sent_at）。

    force 重建會刪除寄送紀錄，呼叫端以此快照寫回新帳單，避免重複通知
    （#283）。仍在投遞中的認領（``delivery_claimed_at`` 非空）不沿用。
    """
    rows = await session.execute(
        select(PaymentReminder.reminder_type, PaymentReminder.sent_at).where(
            PaymentReminder.bill_id == bill_id,
            PaymentReminder.delivery_claimed_at.is_(None),
        )
    )
    return [(kind, sent_at) for kind, sent_at in rows.all()]


async def _snapshot_reminder_setting(
    session: AsyncSession, bank_code: str, billing_month: str
) -> tuple[bool, list[int], ReminderChannel] | None:
    """讀取既有帳單的使用者自訂提醒設定（無設定列則回傳 None）。

    force 重建會刪除舊帳單並產生新 id，呼叫端以此快照在重建後寫回設定。
    """
    stmt = (
        select(ReminderSetting)
        .join(Bill, Bill.id == ReminderSetting.bill_id)
        .where(Bill.bank_code == bank_code, Bill.billing_month == billing_month)
    )
    setting = (await session.execute(stmt)).scalar_one_or_none()
    if setting is None:
        return None
    return setting.enabled, list(setting.days_before), ReminderChannel(setting.channel)


async def delete_existing_bill(
    session: AsyncSession,
    bank_code: str,
    billing_month: str,
) -> bool:
    """刪除指定銀行月份的既有帳單及關聯資料。"""
    stmt = select(Bill).where(
        Bill.bank_code == bank_code,
        Bill.billing_month == billing_month,
    )
    result = await session.execute(stmt)
    bill = result.scalar_one_or_none()

    if bill is None:
        return False

    # 先刪除參照該帳單的提醒資料（FK 無 cascade）：寄送紀錄、設定與橫幅。
    # 重建後的帳單會取得新 id，故設定列一併刪除；使用者自訂的提醒設定由
    # write_parsed_statement 先行快照、重建後再寫回（#103）。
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
    return True


async def create_bill_and_transactions(
    session: AsyncSession,
    parse_result: ParseResult,
    file_path: str | None = None,
) -> Bill:
    """根據 ParseResult 建立 Bill 與 Transaction 記錄。

    Args:
        session: 非同步 DB Session。
        parse_result: Parser 解析結果。
        file_path: 原始 PDF 檔案路徑。

    Returns:
        新建立的 Bill 記錄。
    """
    bill = Bill(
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
        session.add(txn)

    await session.flush()
    return bill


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

    同銀行同帳單月份已有帳單時：非 force 略過寫入；force 先刪除舊帳單與其
    提醒資料再重建，並將使用者自訂的提醒設定（enabled / days_before / channel）、
    已繳狀態、已通知狀態與已送出的提醒紀錄（皆限應繳總額與到期日都沒變時）與交易的手動編輯（手動分類覆寫、備註、標籤、商家別名）寫回新帳單；
    對不到交易的手動編輯不保留並記錄警告（``ccas.parser.manual_edits``）。
    三種情況附件皆標為 ``parsed``。只 flush 不 commit，
    提交或回滾由逐附件持久化（``ccas.shared.attachment_persistence``）負責。
    若同銀行同帳單月份的既有帳單與解析結果總額或到期日不同，會記錄警告；force
    重解析且 file_path 與既有帳單路徑相同時不會警告，而 file_path=None 時
    無法辨識為同一附件。
    """
    bank_code = parse_result.bank_code
    billing_month = parse_result.billing_month
    existing_bill = await get_existing_bill(session, bank_code, billing_month)
    exists = existing_bill is not None
    same_statement_reparse = (
        force
        and file_path is not None
        and existing_bill is not None
        and existing_bill.file_path == file_path
    )
    if (
        existing_bill is not None
        and not same_statement_reparse
        and (
            existing_bill.total_amount != parse_result.total_amount
            or existing_bill.due_date != parse_result.due_date
        )
    ):
        logger.warning(
            "同銀行同帳單月份出現不同帳單資料：bank=%s billing_month=%s "
            "existing_total=%s new_total=%s existing_due_date=%s new_due_date=%s",
            bank_code,
            billing_month,
            existing_bill.total_amount,
            parse_result.total_amount,
            existing_bill.due_date,
            parse_result.due_date,
        )
    if exists and not force:
        outcome = StatementWriteOutcome.SKIPPED
    else:
        saved_setting = None
        saved_rows = None
        was_paid = False
        was_notified = False
        sent_reminders: list[tuple[str, datetime]] = []
        if existing_bill is not None:
            saved_setting = await _snapshot_reminder_setting(
                session, bank_code, billing_month
            )
            saved_rows = await snapshot_bill(session, existing_bill.id)
            # 已繳與已通知狀態只在應繳總額與到期日都沒變時沿用：內容不同的
            # 帳單（例如銀行重新出帳）不能因舊帳單已繳就視為已繳，也該再通知。
            same_statement = (
                existing_bill.total_amount == parse_result.total_amount
                and existing_bill.due_date == parse_result.due_date
            )
            if same_statement:
                was_paid = existing_bill.is_paid
                was_notified = existing_bill.is_notified
                sent_reminders = await _snapshot_sent_reminders(
                    session, existing_bill.id
                )
            await delete_existing_bill(session, bank_code, billing_month)
        new_bill = await create_bill_and_transactions(
            session, parse_result, file_path=file_path
        )
        if was_paid and not new_bill.is_paid:
            new_bill.is_paid = True
        if was_notified:
            new_bill.is_notified = True
        session.add_all(
            PaymentReminder(bill_id=new_bill.id, reminder_type=kind, sent_at=sent_at)
            for kind, sent_at in sent_reminders
        )
        await session.flush()
        if saved_rows is not None:
            report = await restore_edits(session, saved_rows, new_bill.id)
            if report.dropped:
                logger.warning(
                    "force 重解析後有手動編輯對不到交易而未保留：bank=%s "
                    "billing_month=%s dropped=%d edited=%d",
                    bank_code,
                    billing_month,
                    report.dropped,
                    report.edited,
                )
        if saved_setting is not None:
            enabled, days_before, channel = saved_setting
            session.add(
                ReminderSetting(
                    bill_id=new_bill.id,
                    enabled=enabled,
                    days_before=days_before,
                    channel=channel,
                )
            )
            await session.flush()
        outcome = (
            StatementWriteOutcome.REBUILT if exists else StatementWriteOutcome.CREATED
        )
    await update_attachment_status(
        session, attachment, status=StagedAttachmentStatus.PARSED
    )
    return outcome
