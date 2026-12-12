"""Merchant corrections API（商家名稱更正，ADR-0006）。

- ``GET /api/merchant-corrections/texts``：依銀行與解析商家文字分組的交易筆數，
  附目前的更正（排除商家名稱無法辨識）
- ``GET /api/merchant-corrections``：已保存的更正與目前套用筆數
- ``POST /api/merchant-corrections``：套用並記住（同步既有交易）
- ``PUT /api/merchant-corrections/{id}``：修改更正後的商家名稱並重新同步
- ``DELETE /api/merchant-corrections/{id}``：交易還原為解析商家文字後刪除更正

更正與交易改寫在同一個資料庫交易提交。認證由 ``create_app`` 的 router
dependency（``verify_token``）套用。
"""

from __future__ import annotations

import logging
import math

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.deps import PaginationParams
from ccas.api.schemas import (
    ApiResponse,
    MerchantCorrectionApplyResult,
    MerchantCorrectionCreateRequest,
    MerchantCorrectionItem,
    MerchantCorrectionUpdateRequest,
    MerchantTextItem,
    PaginatedResponse,
    PaginationMeta,
)
from ccas.parser.transaction_rows import UNREADABLE_MERCHANT_PLACEHOLDER
from ccas.services.identity import contains_sensitive_data
from ccas.services.merchant_corrections import (
    SyncCounts,
    parsed_text_of_transaction,
    sync_transactions,
)
from ccas.storage.database import get_db_session
from ccas.storage.models import Bill, MerchantCorrection, Transaction

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/merchant-corrections", tags=["merchant-corrections"])

_DUPLICATE_DETAIL = "這家銀行的這段解析商家文字已有商家名稱更正"


def _reject(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def _validate_corrected_text(parsed_text: str, corrected_text: str) -> None:
    """拒絕不會改變任何東西或會讓交易查詢失敗的更正；訊息不回顯輸入。"""
    if corrected_text == parsed_text:
        raise _reject("更正後的商家名稱與解析商家文字相同")
    # The Agent/REST transaction projection refuses a whole page when any
    # merchant looks like a card number or a credential.
    if contains_sensitive_data(corrected_text):
        raise _reject("更正後的商家名稱看起來含有卡號或憑證，請改寫")


async def _get_or_404(session: AsyncSession, correction_id: int) -> MerchantCorrection:
    correction = await session.get(MerchantCorrection, correction_id)
    if correction is None:
        raise HTTPException(
            status_code=404, detail=f"correction_id={correction_id} 不存在"
        )
    return correction


def _to_item(correction: MerchantCorrection, count: int) -> MerchantCorrectionItem:
    return MerchantCorrectionItem(
        id=correction.id,
        bank_code=correction.bank_code,
        parsed_text=correction.parsed_text,
        corrected_text=correction.corrected_text,
        transaction_count=count,
        created_at=correction.created_at,
        updated_at=correction.updated_at,
    )


async def _write_or_422(session: AsyncSession, *, commit: bool) -> None:
    """Flush, or commit, mapping a duplicate correction to a sanitised 422."""
    try:
        if commit:
            await session.commit()
        else:
            await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        # Only the unique (bank_code, parsed_text) constraint can fire here: the
        # text check is validated above. Log the raw error, return a sanitised one.
        logger.warning("Merchant correction IntegrityError: %s", exc.orig)
        raise _reject(_DUPLICATE_DETAIL) from exc


def _apply_result(
    correction: MerchantCorrection, counts: SyncCounts
) -> ApiResponse[MerchantCorrectionApplyResult]:
    return ApiResponse(
        data=MerchantCorrectionApplyResult(
            correction=_to_item(correction, counts.updated_count),
            updated_count=counts.updated_count,
            manual_category_kept_count=counts.manual_category_kept_count,
        )
    )


@router.get("/texts", response_model=PaginatedResponse[MerchantTextItem])
async def list_parsed_texts(
    bank_code: str | None = Query(default=None),
    q: str | None = Query(
        default=None,
        min_length=2,
        description="比對解析商家文字或目前商家名稱（至少 2 字元）",
    ),
    pagination: PaginationParams = Depends(),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[MerchantTextItem]:
    """依銀行與解析商家文字分組，交易筆數多者在前。"""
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
            .offset(pagination.offset)
            .limit(pagination.page_size)
        )
    ).all()
    items = [
        MerchantTextItem(
            bank_code=row.bank_code,
            parsed_text=row.parsed_text,
            transaction_count=int(row.transaction_count),
            corrected_text=row.corrected_text,
            correction_id=row.correction_id,
        )
        for row in rows
    ]
    return PaginatedResponse(
        data=items,
        pagination=PaginationMeta(
            page=pagination.page,
            page_size=pagination.page_size,
            total=total,
            total_pages=math.ceil(total / pagination.page_size) if total else 0,
        ),
    )


@router.get("", response_model=ApiResponse[list[MerchantCorrectionItem]])
async def list_corrections(
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[MerchantCorrectionItem]]:
    """列出已保存的更正（建立順序）與目前套用的交易筆數。"""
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
    return ApiResponse(
        data=[_to_item(correction, int(n or 0)) for correction, n in rows]
    )


@router.post(
    "",
    response_model=ApiResponse[MerchantCorrectionApplyResult],
    status_code=201,
)
async def create_correction(
    body: MerchantCorrectionCreateRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[MerchantCorrectionApplyResult]:
    """套用並記住：保存更正並改寫該銀行所有符合的既有交易。"""
    if body.parsed_text == UNREADABLE_MERCHANT_PLACEHOLDER:
        raise _reject("商家名稱無法辨識不是解析商家文字，請逐筆編輯交易")
    _validate_corrected_text(body.parsed_text, body.corrected_text)
    existing = await session.scalar(
        select(MerchantCorrection.id).where(
            MerchantCorrection.bank_code == body.bank_code,
            MerchantCorrection.parsed_text == body.parsed_text,
        )
    )
    if existing is not None:
        raise _reject(_DUPLICATE_DETAIL)

    correction = MerchantCorrection(
        bank_code=body.bank_code,
        parsed_text=body.parsed_text,
        corrected_text=body.corrected_text,
    )
    session.add(correction)
    # Insert now: a concurrent request can pass the check above, and the
    # query in sync_transactions would otherwise autoflush this insert and
    # raise the duplicate outside the 422 mapping.
    await _write_or_422(session, commit=False)
    counts = await sync_transactions(
        session,
        bank_code=body.bank_code,
        parsed_text=body.parsed_text,
        corrected_text=body.corrected_text,
    )
    await _write_or_422(session, commit=True)
    await session.refresh(correction)
    return _apply_result(correction, counts)


@router.put(
    "/{correction_id}",
    response_model=ApiResponse[MerchantCorrectionApplyResult],
)
async def update_correction(
    correction_id: int,
    body: MerchantCorrectionUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[MerchantCorrectionApplyResult]:
    """修改更正後的商家名稱，並把已套用的交易改為新名稱。"""
    correction = await _get_or_404(session, correction_id)
    _validate_corrected_text(correction.parsed_text, body.corrected_text)
    correction.corrected_text = body.corrected_text
    counts = await sync_transactions(
        session,
        bank_code=correction.bank_code,
        parsed_text=correction.parsed_text,
        corrected_text=body.corrected_text,
    )
    await _write_or_422(session, commit=True)
    await session.refresh(correction)
    return _apply_result(correction, counts)


@router.delete("/{correction_id}", response_model=ApiResponse[dict[str, int]])
async def delete_correction(
    correction_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[dict[str, int]]:
    """把套用的交易還原為解析商家文字，再刪除更正。"""
    correction = await _get_or_404(session, correction_id)
    counts = await sync_transactions(
        session,
        bank_code=correction.bank_code,
        parsed_text=correction.parsed_text,
        corrected_text=None,
    )
    await session.delete(correction)
    await session.commit()
    return ApiResponse(
        data={"id": correction_id, "reverted_count": counts.updated_count}
    )
