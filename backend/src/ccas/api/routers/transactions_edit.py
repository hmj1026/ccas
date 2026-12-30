"""Transaction 編輯 API（bills-management-and-insights §3）。

對單筆 ``transactions`` row 提供：

- ``GET /api/transactions/{id}``：詳情頁讀取（含使用者編輯欄位）
- ``PATCH /api/transactions/{id}``：partial update
  （category/note/tags/merchant_alias）；
  若 body 包含 ``category_id``，同步將 ``manual_category_override`` 設為 ``True``，
  使後續 ``run_classify_job`` 自動跳過該筆，保留使用者編輯結果。
- ``POST /api/transactions/{id}/note``：簡化常用 note 編輯（不影響 manual_override）。
- ``DELETE /api/transactions/{id}/manual-override``：清除 flag 並即時取得一次
  分類判定（``ccas.classifier.Classifier``），與 pipeline 共用同一份判定邏輯。

所有端點都套上 ``verify_token`` dependency（透過 router 全域 dependency）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.schemas import (
    ApiResponse,
    TransactionDetailItem,
    TransactionNoteRequest,
    TransactionUpdateRequest,
)
from ccas.classifier import Classifier
from ccas.storage.database import get_db_session
from ccas.storage.models import Bill, Category, Transaction
from ccas.storage.write_transaction import write_transaction

router = APIRouter(prefix="/api/transactions", tags=["transactions-edit"])


def _to_detail(txn: Transaction, bill: Bill) -> TransactionDetailItem:
    return TransactionDetailItem(
        id=txn.id,
        bill_id=txn.bill_id,
        trans_date=txn.trans_date,
        posting_date=txn.posting_date,
        merchant=txn.merchant,
        amount=txn.amount,
        currency=txn.currency,
        original_amount=txn.original_amount,
        card_last4=txn.card_last4,
        category=txn.category,
        bank_code=bill.bank_code,
        billing_month=bill.billing_month,
        installment_current=txn.installment_current,
        installment_total=txn.installment_total,
        note=txn.note,
        manual_category_override=txn.manual_category_override,
        tags=list(txn.tags or []),
        merchant_alias=txn.merchant_alias,
        updated_at=txn.updated_at,
    )


_REPLACED_DETAIL = "帳單已重新解析，請重新整理後再試"


async def _find_with_bill(
    session: AsyncSession, transaction_id: int
) -> tuple[Transaction, Bill] | None:
    stmt = (
        select(Transaction, Bill)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(Transaction.id == transaction_id)
    )
    row = (await session.execute(stmt)).first()
    return None if row is None else (row[0], row[1])


async def _load_for_edit(
    session: AsyncSession, transaction_id: int
) -> tuple[Transaction, Bill]:
    """取出要修改的 Transaction + Bill；在寫入交易內呼叫。

    強制重新解析讓新交易的 id 都大於舊的，所以不存在且不大於現有最大 id 的
    id 視為已被取代（409），其餘為 404。例外：重建結果沒有任何交易時，舊 id
    之後可能被重用（ADR-0008）。
    """
    found = await _find_with_bill(session, transaction_id)
    if found is not None:
        return found
    last_id = await session.scalar(select(func.max(Transaction.id)))
    if last_id is not None and transaction_id <= last_id:
        raise HTTPException(status_code=409, detail=_REPLACED_DETAIL)
    raise HTTPException(status_code=404, detail="交易不存在")


@router.get(
    "/{transaction_id}",
    response_model=ApiResponse[TransactionDetailItem],
)
async def get_transaction(
    transaction_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[TransactionDetailItem]:
    """讀取單筆交易詳情（含使用者編輯欄位）。"""
    found = await _find_with_bill(session, transaction_id)
    if found is None:
        raise HTTPException(status_code=404, detail="交易不存在")
    txn, bill = found
    return ApiResponse(data=_to_detail(txn, bill))


@router.patch(
    "/{transaction_id}",
    response_model=ApiResponse[TransactionDetailItem],
)
async def update_transaction(
    transaction_id: int,
    body: TransactionUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[TransactionDetailItem]:
    """Partial update。提供 ``category_id`` 時同步 ``manual_category_override = true``。

    - 不存在 → 404；已被重新解析取代 → 409
    - ``category_id`` 對應的 Category row 不存在 → 422
    """
    async with write_transaction(session):
        txn, bill = await _load_for_edit(session, transaction_id)

        if body.category_id is not None:
            cat = await session.get(Category, body.category_id)
            if cat is None:
                raise HTTPException(
                    status_code=422, detail=f"category_id={body.category_id} 不存在"
                )
            txn.category = cat.category
            txn.manual_category_override = True
        if body.note is not None:
            txn.note = body.note
        if body.tags is not None:
            txn.tags = body.tags
        if body.merchant_alias is not None:
            txn.merchant_alias = body.merchant_alias

    await session.refresh(txn)
    return ApiResponse(data=_to_detail(txn, bill))


@router.post(
    "/{transaction_id}/note",
    response_model=ApiResponse[TransactionDetailItem],
    deprecated=True,
)
async def set_transaction_note(
    transaction_id: int,
    body: TransactionNoteRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[TransactionDetailItem]:
    """僅更新 note 欄位（不影響 manual_category_override）。

    .. deprecated::
        與 ``PATCH /api/transactions/{id}``（只給 ``note`` 時）行為等價，
        前端已統一改用 PATCH。本端點保留相容性，將於下個 major 版本移除
        （屆時一併清除 ``TransactionNoteRequest`` schema）。
    """
    async with write_transaction(session):
        txn, bill = await _load_for_edit(session, transaction_id)
        txn.note = body.note
    await session.refresh(txn)
    return ApiResponse(data=_to_detail(txn, bill))


@router.delete(
    "/{transaction_id}/manual-override",
    response_model=ApiResponse[TransactionDetailItem],
)
async def clear_manual_override(
    transaction_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[TransactionDetailItem]:
    """清除 manual_override flag，並以分類判定即時重新分類。

    與 pipeline classify 階段共用同一個 :class:`ccas.classifier.Classifier`，
    使用者按下重置後立即看到的分類結果，即等於下次 pipeline 跑出的結果。
    """
    async with write_transaction(session):
        txn, bill = await _load_for_edit(session, transaction_id)

        txn.manual_category_override = False

        classifier = await Classifier.load(session)
        decision = await classifier.decide(txn)
        # The override flag was cleared above, so the decision always carries one.
        assert decision.category is not None
        txn.category = decision.category

    await session.refresh(txn)
    return ApiResponse(data=_to_detail(txn, bill))
