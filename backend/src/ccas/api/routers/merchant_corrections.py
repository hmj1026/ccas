"""Merchant corrections API（商家名稱更正，ADR-0006）。

- ``GET /api/merchant-corrections/texts``：依銀行與解析商家文字分組的交易筆數，
  附目前的更正（排除商家名稱無法辨識）
- ``GET /api/merchant-corrections``：已保存的更正與目前套用筆數
- ``POST /api/merchant-corrections``：套用並記住（同步既有交易）
- ``PUT /api/merchant-corrections/{id}``：修改更正後的商家名稱並重新同步
- ``DELETE /api/merchant-corrections/{id}``：交易還原為解析商家文字後刪除更正

規則、查詢與資料庫交易在 ``ccas.services.merchant_corrections``；這裡只把領域
錯誤轉成 HTTP：不存在為 404，其餘規則違反為 422。認證由 ``create_app`` 的
router dependency（``verify_token``）套用。
"""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, HTTPException, Query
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
from ccas.services import merchant_corrections as corrections
from ccas.storage.database import get_db_session
from ccas.storage.models import MerchantCorrection

router = APIRouter(prefix="/api/merchant-corrections", tags=["merchant-corrections"])


def _http_error(exc: corrections.MerchantCorrectionError) -> HTTPException:
    status = 404 if isinstance(exc, corrections.CorrectionNotFoundError) else 422
    return HTTPException(status_code=status, detail=str(exc))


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


def _apply_result(
    applied: corrections.AppliedCorrection,
) -> ApiResponse[MerchantCorrectionApplyResult]:
    counts = applied.counts
    return ApiResponse(
        data=MerchantCorrectionApplyResult(
            correction=_to_item(applied.correction, counts.updated_count),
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
    page = await corrections.list_parsed_texts(
        session,
        bank_code=bank_code,
        q=q,
        offset=pagination.offset,
        limit=pagination.page_size,
    )
    total = page.total
    return PaginatedResponse(
        data=[
            MerchantTextItem(
                bank_code=row.bank_code,
                parsed_text=row.parsed_text,
                transaction_count=row.transaction_count,
                corrected_text=row.corrected_text,
                correction_id=row.correction_id,
            )
            for row in page.rows
        ],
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
    rows = await corrections.list_corrections(session)
    return ApiResponse(data=[_to_item(correction, n) for correction, n in rows])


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
    try:
        applied = await corrections.create_correction(
            session,
            bank_code=body.bank_code,
            parsed_text=body.parsed_text,
            corrected_text=body.corrected_text,
        )
    except corrections.MerchantCorrectionError as exc:
        raise _http_error(exc) from exc
    return _apply_result(applied)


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
    try:
        applied = await corrections.update_correction(
            session, correction_id, corrected_text=body.corrected_text
        )
    except corrections.MerchantCorrectionError as exc:
        raise _http_error(exc) from exc
    return _apply_result(applied)


@router.delete("/{correction_id}", response_model=ApiResponse[dict[str, int]])
async def delete_correction(
    correction_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[dict[str, int]]:
    """把套用的交易還原為解析商家文字，再刪除更正。"""
    try:
        reverted = await corrections.delete_correction(session, correction_id)
    except corrections.MerchantCorrectionError as exc:
        raise _http_error(exc) from exc
    return ApiResponse(data={"id": correction_id, "reverted_count": reverted})
