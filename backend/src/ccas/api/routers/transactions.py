"""Transactions API：交易查詢、篩選、分頁。

CSV / xlsx 匯出由 ``ccas.api.routers.exports`` 提供（see §8）。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.agent_route import AgentQueryRoute
from ccas.api.deps import PaginationParams
from ccas.api.schemas import (
    PaginatedResponse,
    PaginationMeta,
    SortLiteral,
    TransactionItem,
)
from ccas.services.transactions import query_transactions
from ccas.storage.database import get_db_session

router = APIRouter(
    prefix="/api/transactions", tags=["transactions"], route_class=AgentQueryRoute
)


@router.get("", response_model=PaginatedResponse[TransactionItem])
async def list_transactions(
    month: str | None = Query(
        default=None,
        description="月份（YYYY-MM），與 year 互斥，month 優先",
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
    ),
    year: int | None = Query(default=None, ge=2000, le=2099, description="年度篩選"),
    pagination: PaginationParams = Depends(),
    bank_code: str | None = Query(default=None),
    category: str | None = Query(default=None),
    q: str | None = Query(
        default=None,
        min_length=2,
        description="商家名稱搜尋（至少 2 字元，避免昂貴的全表掃描）",
    ),
    sort: SortLiteral = Query(default="trans_date_desc", description="排序"),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[TransactionItem]:
    """查詢交易明細，支援月份、年度、銀行、分類篩選與分頁。"""
    projection = await query_transactions(
        session,
        month=month,
        year=year,
        bank_code=bank_code,
        category=category,
        q=q,
        sort=sort,
        page=pagination.page,
        page_size=pagination.page_size,
    )

    items = [
        TransactionItem.model_validate(item, from_attributes=True)
        for item in projection.rest_items
    ]
    return PaginatedResponse(
        data=items,
        pagination=PaginationMeta(
            page=projection.payload.pagination.page,
            page_size=projection.payload.pagination.page_size,
            total=projection.payload.pagination.total,
            total_pages=projection.payload.pagination.total_pages,
        ),
    )
