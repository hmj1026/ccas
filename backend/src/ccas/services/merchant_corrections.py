"""商家名稱更正（Merchant Correction，ADR-0006）的唯一擁有者。

- 解析時套用：``parser.staging`` 每張帳單以 :func:`load_corrections` 載入一次該
  銀行的更正，逐筆以 :func:`correct_merchant` 完全相等比對解析商家文字。
- 建立、修改、刪除：:func:`create_correction`、:func:`update_correction`、
  :func:`delete_correction` 驗證規則，並在同一個寫入交易
  （``ccas.storage.write_transaction``）內以 :func:`sync_transactions` 改寫既有交易。
- 查詢：:func:`list_parsed_texts`、:func:`list_corrections`。

比對一律用解析商家文字（``COALESCE(parsed_merchant, merchant)``），所以更正不會
接續。商家名稱無法辨識的佔位文字不是解析商家文字，永遠不改寫。規則違反以
:class:`MerchantCorrectionError` 子類別回報，訊息不回顯輸入。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.classifier.decision import Classifier
from ccas.services.identity import contains_sensitive_data
from ccas.shared.merchants import UNREADABLE_MERCHANT_PLACEHOLDER, parsed_text_of
from ccas.shared.payment_rows import classify_transaction
from ccas.storage.models import Bill, MerchantCorrection, Transaction
from ccas.storage.write_transaction import write_transaction

__all__ = [
    "AppliedCorrection",
    "CorrectionNotFoundError",
    "CorrectionRejectedError",
    "DuplicateCorrectionError",
    "MerchantCorrectionError",
    "ParsedTextPage",
    "ParsedTextRow",
    "SyncCounts",
    "correct_merchant",
    "create_correction",
    "delete_correction",
    "list_corrections",
    "list_parsed_texts",
    "load_corrections",
    "parsed_text_of",
    "parsed_text_of_transaction",
    "sync_transactions",
    "update_correction",
]

logger = logging.getLogger(__name__)


class MerchantCorrectionError(Exception):
    """商家名稱更正規則違反；訊息可直接給使用者，不含輸入文字。"""


class CorrectionRejectedError(MerchantCorrectionError):
    """更正不會改變任何東西、改寫佔位文字，或含卡號／憑證樣式。"""


class DuplicateCorrectionError(CorrectionRejectedError):
    """該銀行的該段解析商家文字已有更正（含並行請求撞上唯一鍵）。"""

    def __init__(self) -> None:
        super().__init__("這家銀行的這段解析商家文字已有商家名稱更正")


class CorrectionNotFoundError(MerchantCorrectionError):
    """指定的更正不存在。"""

    def __init__(self, correction_id: int) -> None:
        super().__init__(f"correction_id={correction_id} 不存在")
        self.correction_id = correction_id


@dataclass(frozen=True)
class SyncCounts:
    """同步結果：改寫的交易筆數，以及其中保留手動分類覆寫的筆數。"""

    updated_count: int
    manual_category_kept_count: int


@dataclass(frozen=True)
class AppliedCorrection:
    """已 commit 的更正與這次同步的結果。"""

    correction: MerchantCorrection
    counts: SyncCounts


@dataclass(frozen=True)
class ParsedTextRow:
    """一家銀行的一段解析商家文字、交易筆數與目前的更正。"""

    bank_code: str
    parsed_text: str
    transaction_count: int
    corrected_text: str | None
    correction_id: int | None


@dataclass(frozen=True)
class ParsedTextPage:
    total: int
    rows: Sequence[ParsedTextRow]


def parsed_text_of_transaction() -> ColumnElement[str]:
    """SQL 版的交易解析商家文字，對應 :func:`ccas.shared.merchants.parsed_text_of`。"""
    return func.coalesce(Transaction.parsed_merchant, Transaction.merchant)


# ---------------------------------------------------------------------------
# 解析時套用
# ---------------------------------------------------------------------------


async def load_corrections(session: AsyncSession, bank_code: str) -> Mapping[str, str]:
    """回傳該銀行的 ``{解析商家文字: 更正後的商家名稱}``。"""
    rows = await session.execute(
        select(MerchantCorrection.parsed_text, MerchantCorrection.corrected_text).where(
            MerchantCorrection.bank_code == bank_code
        )
    )
    return {parsed_text: corrected_text for parsed_text, corrected_text in rows.all()}


def correct_merchant(
    corrections: Mapping[str, str], parsed_text: str
) -> tuple[str, str | None]:
    """回傳 ``(merchant, parsed_merchant)``。

    沒有符合的更正或文字為佔位文字時回傳 ``(parsed_text, None)``；符合時回傳
    ``(更正後的商家名稱, parsed_text)``。
    """
    if parsed_text == UNREADABLE_MERCHANT_PLACEHOLDER:
        return parsed_text, None
    corrected = corrections.get(parsed_text)
    if corrected is None:
        return parsed_text, None
    return corrected, parsed_text


# ---------------------------------------------------------------------------
# 同步既有交易
# ---------------------------------------------------------------------------


async def sync_transactions(
    session: AsyncSession,
    *,
    bank_code: str,
    parsed_text: str,
    corrected_text: str | None,
) -> SyncCounts:
    """把該銀行解析商家文字為 ``parsed_text`` 的交易改為 ``corrected_text``。

    ``corrected_text`` 為 ``None`` 時（刪除更正）還原為解析商家文字並清除
    ``parsed_merchant``。每筆交易依新商家名稱重新判定交易性質與消費類別；
    手動分類覆寫的交易保留既有消費類別。不碰商家別名，只 flush 不 commit。
    """
    rows = (
        (
            await session.execute(
                select(Transaction)
                .join(Bill, Transaction.bill_id == Bill.id)
                .where(
                    Bill.bank_code == bank_code,
                    parsed_text_of_transaction() == parsed_text,
                )
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return SyncCounts(updated_count=0, manual_category_kept_count=0)

    classifier = await Classifier.load(session)
    kept = 0
    for txn in rows:
        if corrected_text is None:
            txn.merchant = parsed_text
            txn.parsed_merchant = None
        else:
            txn.merchant = corrected_text
            txn.parsed_merchant = parsed_text
        txn.kind = classify_transaction(bank_code, txn.merchant, txn.amount)
        decision = await classifier.decide(txn)
        if decision.category is None:
            kept += 1
        else:
            txn.category = decision.category
    await session.flush()
    return SyncCounts(updated_count=len(rows), manual_category_kept_count=kept)


# ---------------------------------------------------------------------------
# 建立、修改、刪除
# ---------------------------------------------------------------------------


def _validate_corrected_text(parsed_text: str, corrected_text: str) -> None:
    if corrected_text == parsed_text:
        raise CorrectionRejectedError("更正後的商家名稱與解析商家文字相同")
    # The Agent/REST transaction projection refuses a whole page when any
    # merchant looks like a card number or a credential.
    if contains_sensitive_data(corrected_text):
        raise CorrectionRejectedError("更正後的商家名稱看起來含有卡號或憑證，請改寫")


async def _get(session: AsyncSession, correction_id: int) -> MerchantCorrection:
    correction = await session.get(MerchantCorrection, correction_id)
    if correction is None:
        raise CorrectionNotFoundError(correction_id)
    return correction


async def _insert(session: AsyncSession) -> None:
    """Flush the new correction; the unique ``(bank_code, parsed_text)`` key
    becomes a :class:`DuplicateCorrectionError`."""
    try:
        await session.flush()
    except IntegrityError as exc:
        # Only the unique key can fire here: the text check ran above. Log the
        # raw error; the domain error carries a sanitised message.
        logger.warning("Merchant correction IntegrityError: %s", exc.orig)
        raise DuplicateCorrectionError() from exc


async def create_correction(
    session: AsyncSession,
    *,
    bank_code: str,
    parsed_text: str,
    corrected_text: str,
) -> AppliedCorrection:
    """保存更正並改寫該銀行所有符合的既有交易，於同一個資料庫交易 commit。"""
    if parsed_text == UNREADABLE_MERCHANT_PLACEHOLDER:
        raise CorrectionRejectedError(
            "商家名稱無法辨識不是解析商家文字，請逐筆編輯交易"
        )
    _validate_corrected_text(parsed_text, corrected_text)
    async with write_transaction(session):
        existing = await session.scalar(
            select(MerchantCorrection.id).where(
                MerchantCorrection.bank_code == bank_code,
                MerchantCorrection.parsed_text == parsed_text,
            )
        )
        if existing is not None:
            raise DuplicateCorrectionError()

        correction = MerchantCorrection(
            bank_code=bank_code, parsed_text=parsed_text, corrected_text=corrected_text
        )
        session.add(correction)
        # Insert now: the query in sync_transactions would otherwise autoflush
        # this insert and raise a duplicate outside the mapping.
        await _insert(session)
        counts = await sync_transactions(
            session,
            bank_code=bank_code,
            parsed_text=parsed_text,
            corrected_text=corrected_text,
        )
    await session.refresh(correction)
    return AppliedCorrection(correction=correction, counts=counts)


async def update_correction(
    session: AsyncSession, correction_id: int, *, corrected_text: str
) -> AppliedCorrection:
    """修改更正後的商家名稱，並把已套用的交易改為新名稱。"""
    async with write_transaction(session):
        correction = await _get(session, correction_id)
        _validate_corrected_text(correction.parsed_text, corrected_text)
        correction.corrected_text = corrected_text
        counts = await sync_transactions(
            session,
            bank_code=correction.bank_code,
            parsed_text=correction.parsed_text,
            corrected_text=corrected_text,
        )
    await session.refresh(correction)
    return AppliedCorrection(correction=correction, counts=counts)


async def delete_correction(session: AsyncSession, correction_id: int) -> int:
    """把套用的交易還原為解析商家文字後刪除更正；回傳還原筆數。"""
    async with write_transaction(session):
        correction = await _get(session, correction_id)
        counts = await sync_transactions(
            session,
            bank_code=correction.bank_code,
            parsed_text=correction.parsed_text,
            corrected_text=None,
        )
        await session.delete(correction)
    return counts.updated_count


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------


async def list_parsed_texts(
    session: AsyncSession,
    *,
    bank_code: str | None = None,
    q: str | None = None,
    offset: int,
    limit: int,
) -> ParsedTextPage:
    """依銀行與解析商家文字分組（排除佔位文字），交易筆數多者在前。

    ``q`` 比對解析商家文字或目前商家名稱。
    """
    parsed_text = parsed_text_of_transaction().label("parsed_text")
    count = func.count(Transaction.id).label("transaction_count")
    grouped = (
        select(
            Bill.bank_code,
            parsed_text,
            count,
            MerchantCorrection.corrected_text,
            MerchantCorrection.id.label("correction_id"),
        )
        .join(Bill, Transaction.bill_id == Bill.id)
        .outerjoin(
            MerchantCorrection,
            and_(
                MerchantCorrection.bank_code == Bill.bank_code,
                MerchantCorrection.parsed_text == parsed_text_of_transaction(),
            ),
        )
        .where(parsed_text_of_transaction() != UNREADABLE_MERCHANT_PLACEHOLDER)
        .group_by(
            Bill.bank_code,
            parsed_text_of_transaction(),
            MerchantCorrection.id,
            MerchantCorrection.corrected_text,
        )
    )
    if bank_code:
        grouped = grouped.where(Bill.bank_code == bank_code)
    if q:
        grouped = grouped.where(
            or_(
                parsed_text_of_transaction().contains(q, autoescape=True),
                Transaction.merchant.contains(q, autoescape=True),
            )
        )

    total = int(
        await session.scalar(select(func.count()).select_from(grouped.subquery())) or 0
    )
    rows = (
        await session.execute(
            grouped.order_by(count.desc(), Bill.bank_code, parsed_text_of_transaction())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return ParsedTextPage(
        total=total,
        rows=[
            ParsedTextRow(
                bank_code=row.bank_code,
                parsed_text=row.parsed_text,
                transaction_count=int(row.transaction_count),
                corrected_text=row.corrected_text,
                correction_id=row.correction_id,
            )
            for row in rows
        ],
    )


async def list_corrections(
    session: AsyncSession,
) -> list[tuple[MerchantCorrection, int]]:
    """已保存的更正（建立順序）與目前套用的交易筆數。"""
    applied = (
        select(
            Bill.bank_code.label("bank_code"),
            Transaction.parsed_merchant.label("parsed_text"),
            func.count(Transaction.id).label("transaction_count"),
        )
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(Transaction.parsed_merchant.is_not(None))
        .group_by(Bill.bank_code, Transaction.parsed_merchant)
        .subquery()
    )
    rows = (
        await session.execute(
            select(MerchantCorrection, applied.c.transaction_count)
            .outerjoin(
                applied,
                and_(
                    applied.c.bank_code == MerchantCorrection.bank_code,
                    applied.c.parsed_text == MerchantCorrection.parsed_text,
                ),
            )
            .order_by(MerchantCorrection.id)
        )
    ).all()
    return [(correction, int(n or 0)) for correction, n in rows]
