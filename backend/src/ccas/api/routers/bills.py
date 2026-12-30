"""Bills API：帳單列表、狀態更新、PDF 下載。"""

import asyncio
import logging
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ccas.api.agent_route import AgentQueryRoute
from ccas.api.deps import PaginationParams
from ccas.api.schemas import (
    ApiResponse,
    BillItem,
    BillUpdateRequest,
    PaginatedResponse,
    PaginationMeta,
    TransactionItem,
)
from ccas.config import get_settings
from ccas.services.bills import BillRead, get_payment_due
from ccas.services.bills import list_bills as service_list_bills
from ccas.services.schemas import AgentBill
from ccas.storage.database import get_db_session
from ccas.storage.models import Bill, Transaction
from ccas.storage.paths import resolve_staged_path
from ccas.storage.queries import fetch_bank_names
from ccas.storage.secrets import MasterKeyMismatchError
from ccas.storage.statement_pdfs import InvalidStatementPdfError, read_statement_pdf
from ccas.storage.write_transaction import write_transaction

router = APIRouter(prefix="/api/bills", tags=["bills"], route_class=AgentQueryRoute)
logger = logging.getLogger(__name__)

# 防護上限：單一帳單交易明細一次最多回傳的筆數，避免異常帳單拖垮回應。
# 正常帳單遠低於此值；完整筆數另透過 X-Total-Count header 暴露。
TRANSACTIONS_HARD_LIMIT = 500


def _bill_read_to_bill_item(bill: BillRead) -> BillItem:
    """Map one native bill read into the REST response schema."""
    pdf_url = f"/api/bills/{bill.id}/pdf" if bill.has_pdf else None
    return BillItem(
        id=bill.id,
        bank_code=bill.bank_code,
        bank_name=bill.bank_name,
        billing_month=bill.billing_month,
        total_amount=bill.total_amount,
        min_payment=bill.min_payment,
        foreign_balances=list(bill.foreign_balances),
        closing_date=bill.closing_date,
        due_date=bill.due_date,
        is_paid=bill.is_paid,
        pdf_url=pdf_url,
        created_at=bill.created_at,
    )


def _resolve_bill_pdf_path(file_path: str, allowed_root: str) -> Path:
    """解析並驗證帳單 PDF 路徑是否仍位於允許根目錄下（共用 ``resolve_staged_path``）。

    若儲存路徑來自不同執行環境（例如本機匯入後改跑 Docker），
    由 ``resolve_staged_path`` 依 ``bank_code/filename`` 白名單驗證並重新接到
    目前 ``staging_dir`` 下。
    """
    raw = Path(file_path)
    # Normalize symlinked absolute prefixes (e.g. /var -> /private/var on macOS)
    # while leaving relative paths untouched so resolve_staged_path resolves them
    # strictly against allowed_root rather than CWD.
    candidate = str(raw.resolve()) if raw.is_absolute() else file_path
    try:
        pdf_path = resolve_staged_path(allowed_root, candidate)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="PDF 路徑不在允許範圍內") from exc

    if not pdf_path.is_file():
        raise HTTPException(status_code=404, detail="PDF 檔案不存在")
    return pdf_path


@router.get("", response_model=PaginatedResponse[BillItem])
async def list_bills(
    month: str | None = Query(
        default=None,
        description="月份（YYYY-MM），與 year 互斥，month 優先",
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
    ),
    year: int | None = Query(default=None, ge=2000, le=2099, description="年度篩選"),
    bank_code: str | None = Query(default=None, description="銀行代碼篩選"),
    status: str = Query(
        default="all",
        pattern="^(all|paid|unpaid)$",
        description="帳單狀態篩選",
    ),
    pagination: PaginationParams = Depends(),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[BillItem]:
    """取得帳單清單，可依月份、年度、銀行與付款狀態篩選，支援分頁。"""
    projection = await service_list_bills(
        session,
        month=month,
        year=year,
        bank_code=bank_code,
        status=status,
        page=pagination.page,
        page_size=pagination.page_size,
    )

    return PaginatedResponse(
        data=[_bill_read_to_bill_item(bill) for bill in projection.rest_items],
        pagination=PaginationMeta(
            page=projection.payload.pagination.page,
            page_size=projection.payload.pagination.page_size,
            total=projection.payload.pagination.total,
            total_pages=projection.payload.pagination.total_pages,
        ),
    )


@router.get("/payment-due", response_model=ApiResponse[list[AgentBill]])
async def list_payment_due(
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[AgentBill]]:
    """取得未繳帳單到期清單。"""
    projection = await get_payment_due(session)

    return ApiResponse(data=projection.payload.data)


@router.patch("/{bill_id}", response_model=ApiResponse[BillItem])
async def update_bill(
    bill_id: int,
    body: BillUpdateRequest,
    session: AsyncSession = Depends(get_db_session),
):
    """更新帳單付款狀態。"""
    async with write_transaction(session):
        bill = await _get_bill_or_404(session, bill_id)
        bank_names = await fetch_bank_names(session)

        if bill.due_date is None and not body.is_paid:
            # Nothing is owed on a bill the bank marked 無需繳款, so it stays
            # settled and out of every unpaid list and reminder.
            raise HTTPException(
                status_code=409, detail=f"帳單 #{bill_id} 無需繳款，無法標為未繳"
            )
        bill.is_paid = body.is_paid

    native_bill = BillRead.from_bill(
        bill,
        bank_name=bank_names.get(bill.bank_code),
    )
    return ApiResponse(data=_bill_read_to_bill_item(native_bill))


@router.get(
    "/{bill_id}/transactions",
    response_model=ApiResponse[list[TransactionItem]],
)
async def list_bill_transactions(
    bill_id: int,
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[list[TransactionItem]]:
    """取得指定帳單的交易明細，依交易日期升序排列。

    為避免異常帳單（極端交易筆數）拖垮回應，隱式上限為 ``TRANSACTIONS_HARD_LIMIT``
    筆；完整筆數透過 ``X-Total-Count`` header 暴露。正常帳單遠低於此上限。
    """
    await _get_bill_or_404(session, bill_id)

    total = (
        await session.execute(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.bill_id == bill_id)
        )
    ).scalar_one()

    stmt = (
        select(Transaction, Bill.bank_code, Bill.billing_month)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(Transaction.bill_id == bill_id)
        .order_by(Transaction.trans_date)
        .limit(TRANSACTIONS_HARD_LIMIT)
    )
    rows = (await session.execute(stmt)).all()
    response.headers["X-Total-Count"] = str(total)
    # 截斷時在 body 內 in-band 提示（不只靠 header），避免消費者誤判資料完整。
    message = (
        f"交易筆數超過上限，僅回傳前 {TRANSACTIONS_HARD_LIMIT} 筆（共 {total} 筆）"
        if total > TRANSACTIONS_HARD_LIMIT
        else ""
    )

    return ApiResponse(
        message=message,
        data=[
            TransactionItem(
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
                bank_code=bank_code,
                billing_month=billing_month,
            )
            for txn, bank_code, billing_month in rows
        ],
    )


@router.get("/{bill_id}/pdf")
async def download_bill_pdf(
    bill_id: int,
    session: AsyncSession = Depends(get_db_session),
):
    """下載帳單原始 PDF 檔案。"""
    bill = await _get_bill_or_404(session, bill_id)

    if not bill.file_path:
        raise HTTPException(status_code=404, detail="此帳單沒有對應的 PDF 檔案")

    # 僅允許讀取 staging 根目錄下的 PDF 檔案
    settings = get_settings()
    pdf_path = _resolve_bill_pdf_path(bill.file_path, settings.staging_dir)

    try:
        pdf_bytes = await asyncio.to_thread(
            read_statement_pdf, pdf_path, settings.master_key_manager
        )
    except MasterKeyMismatchError as exc:
        logger.error("Stored statement PDF key mismatch")
        raise HTTPException(
            status_code=503,
            detail="Stored statement PDF is unavailable.",
        ) from exc
    except InvalidStatementPdfError as exc:
        logger.warning("Stored statement PDF is invalid: %s", pdf_path.name)
        raise HTTPException(
            status_code=422,
            detail="Stored statement PDF is invalid.",
        ) from exc
    except FileNotFoundError as exc:
        logger.warning("Stored statement PDF is missing: %s", pdf_path.name)
        raise HTTPException(
            status_code=404,
            detail="Stored statement PDF is unavailable.",
        ) from exc
    except OSError as exc:
        logger.error("Stored statement PDF could not be read: %s", pdf_path.name)
        raise HTTPException(
            status_code=503,
            detail="Stored statement PDF could not be read.",
        ) from exc

    filename = quote(pdf_path.name, safe="")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


async def _get_bill_or_404(session: AsyncSession, bill_id: int) -> Bill:
    """Fetch a Bill by ID, raising HTTP 404 if not found.

    Args:
        session: Active async database session.
        bill_id: Primary key of the bill to fetch.

    Returns:
        The matching Bill ORM instance.

    Raises:
        HTTPException: 404 if no bill with the given ID exists.
    """
    stmt = (
        select(Bill)
        .options(selectinload(Bill.foreign_balances))
        .where(Bill.id == bill_id)
    )
    result = await session.execute(stmt)
    bill = result.scalar_one_or_none()
    if bill is None:
        raise HTTPException(status_code=404, detail=f"找不到帳單 #{bill_id}")
    return bill
