"""Staged Attachments API：查詢、忽略、還原與重試帳單附件。

主要用途：讓前端能夠提醒使用者哪些附件需要注意（例如
``fetch_expired``、``fetch_credentials_missing``、``failed``、``parse_failed``），並解釋原因。刻意
**不** 暴露檔案系統路徑與 Gmail 內部識別，避免洩漏實作細節。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import cast, get_args

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from rq import Queue
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.deps import PaginationParams
from ccas.api.routers.pipeline import get_redis_client
from ccas.api.schemas import (
    ApiResponse,
    PaginatedResponse,
    PaginationMeta,
    PipelineTriggerData,
    StagedAttachmentBulkResult,
    StagedAttachmentIdsRequest,
    StagedAttachmentItem,
    StagedAttachmentStatusLiteral,
    StagedAttachmentSupersededBy,
)
from ccas.config import get_settings
from ccas.pipeline.submission import (
    PipelineEnqueueError,
    RqPipelineQueue,
    submit_pipeline,
)
from ccas.services.operations import active_pipeline_run_id
from ccas.services.staged_attachments import (
    RETRYABLE_STATUSES,
    AttachmentsNotFoundError,
    AttachmentsNotIgnorableError,
    AttentionInfo,
    describe_attention,
    set_ignored,
)
from ccas.storage.database import get_db_session
from ccas.storage.models import StagedAttachment
from ccas.storage.paths import normalize_bank_code
from ccas.storage.queries import fetch_bank_names

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/staged-attachments", tags=["staged-attachments"])

_ALLOWED_STATUSES: frozenset[str] = frozenset(get_args(StagedAttachmentStatusLiteral))


def _parse_status_csv(status_csv: str | None) -> list[str]:
    """解析逗號分隔的 status filter 並驗證白名單；含未知值拋 422。"""
    if not status_csv:
        return []
    out: list[str] = []
    invalid: list[str] = []
    for raw in status_csv.split(","):
        token = raw.strip()
        if not token:
            continue
        if token in _ALLOWED_STATUSES:
            out.append(token)
        else:
            invalid.append(token)
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"不支援的 status 值：{', '.join(invalid)}",
        )
    return out


def _today() -> date:
    return date.today()


def _to_item(
    record: StagedAttachment,
    bank_names: dict[str, str],
    info: AttentionInfo,
) -> StagedAttachmentItem:
    return StagedAttachmentItem(
        id=record.id,
        ignored_at=record.ignored_at,
        attention=info.attention,
        superseded_by=StagedAttachmentSupersededBy(
            bill_id=info.superseded_by.bill_id,
            billing_month=info.superseded_by.billing_month,
        )
        if info.superseded_by
        else None,
        outside_lookback=info.outside_lookback,
        retryable=info.retryable,
        bank_code=record.bank_code,
        bank_name=bank_names.get(record.bank_code),
        status=cast(StagedAttachmentStatusLiteral, record.status),
        original_filename=record.original_filename,
        message_date=record.message_date,
        error_reason=record.error_reason,
        source_type=record.source_type,
        created_at=record.created_at,
    )


@router.get("", response_model=PaginatedResponse[StagedAttachmentItem])
async def list_staged_attachments(
    status: str | None = Query(
        default=None,
        description=(
            "附件狀態篩選（逗號分隔，例：fetch_expired,fetch_credentials_missing,failed）。"
            "未指定時回傳全部狀態。"
        ),
    ),
    bank_code: str | None = Query(default=None, description="銀行代碼篩選"),
    pagination: PaginationParams = Depends(),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[StagedAttachmentItem]:
    """取得 staged_attachments 列表，支援 status/bank_code 過濾與分頁。

    排序：未忽略優先，再依 ``message_date DESC, id DESC``（最新訊息優先）。
    """
    statuses = _parse_status_csv(status)
    normalized_bank_code: str | None = None
    if bank_code is not None:
        try:
            normalized_bank_code = normalize_bank_code(bank_code)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"無效的 bank_code：{bank_code}"
            ) from exc
    bank_names = await fetch_bank_names(session)

    stmt = select(StagedAttachment).order_by(
        StagedAttachment.ignored_at.is_not(None).asc(),
        StagedAttachment.message_date.desc(),
        StagedAttachment.id.desc(),
    )
    if statuses:
        stmt = stmt.where(StagedAttachment.status.in_(statuses))
    if normalized_bank_code is not None:
        stmt = stmt.where(StagedAttachment.bank_code == normalized_bank_code)

    total = (
        await session.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()

    paged = stmt.offset(pagination.offset).limit(pagination.page_size)
    records = (await session.execute(paged)).scalars().all()

    info = await describe_attention(
        session,
        records,
        lookback_days=get_settings().ingest_lookback_days,
        today=_today(),
    )
    total_pages = max(1, (total + pagination.page_size - 1) // pagination.page_size)
    return PaginatedResponse(
        data=[_to_item(r, bank_names, info[r.id]) for r in records],
        pagination=PaginationMeta(
            page=pagination.page,
            page_size=pagination.page_size,
            total=total,
            total_pages=total_pages,
        ),
    )


async def _change_ignore(
    session: AsyncSession, body: StagedAttachmentIdsRequest, *, ignored: bool
) -> ApiResponse[StagedAttachmentBulkResult]:
    try:
        n = await set_ignored(session, body.ids, ignored=ignored)
    except (AttachmentsNotFoundError, AttachmentsNotIgnorableError) as exc:
        ids = ", ".join(map(str, exc.ids))
        if isinstance(exc, AttachmentsNotFoundError):
            raise HTTPException(404, detail=f"找不到帳單附件：id={ids}") from exc
        raise HTTPException(
            409, detail=f"只有待注意的帳單附件可以忽略：id={ids}"
        ) from exc
    action = "忽略" if ignored else "還原"
    return ApiResponse(
        data=StagedAttachmentBulkResult(updated=n), message=f"已{action} {n} 筆附件"
    )


@router.post("/ignore")
async def ignore_attachments(
    body: StagedAttachmentIdsRequest, session: AsyncSession = Depends(get_db_session)
) -> ApiResponse[StagedAttachmentBulkResult]:
    return await _change_ignore(session, body, ignored=True)


@router.post("/restore")
async def restore_attachments(
    body: StagedAttachmentIdsRequest, session: AsyncSession = Depends(get_db_session)
) -> ApiResponse[StagedAttachmentBulkResult]:
    return await _change_ignore(session, body, ignored=False)


@router.post(
    "/{attachment_id}/retry",
    status_code=202,
    response_model=ApiResponse[PipelineTriggerData],
)
async def retry_attachment(
    attachment_id: int, session: AsyncSession = Depends(get_db_session)
) -> ApiResponse[PipelineTriggerData] | JSONResponse:
    async def check_retryable(session: AsyncSession) -> StagedAttachment:
        row = await session.get(StagedAttachment, attachment_id)
        if row is None:
            raise HTTPException(404, detail="找不到帳單附件")
        if row.ignored_at is not None:
            raise HTTPException(409, detail="已忽略的帳單附件請先還原再重試")
        if row.status not in RETRYABLE_STATUSES:
            raise HTTPException(
                409, detail=f"此狀態的帳單附件不支援單筆重試：{row.status}"
            )
        if await active_pipeline_run_id(session) is not None:
            raise HTTPException(
                409, detail="已有 pipeline 正在執行或排隊中，請稍後再試"
            )
        return row

    # Fails fast; the same check runs again in the transaction that queues the run.
    row = await check_retryable(session)
    params = {
        "force": False,
        "bank_code": row.bank_code,
        "year": None,
        "month": None,
        "from_stage": None,
        "to_stage": None,
        "attachment_id": row.id,
    }
    queue = Queue(connection=get_redis_client())
    try:
        result = await submit_pipeline(
            session,
            RqPipelineQueue(queue),
            params,
            triggered_by="api",
            pre_insert=check_retryable,
        )
    except PipelineEnqueueError as exc:
        return JSONResponse(
            status_code=503,
            content={"success": False, "message": str(exc), "data": None},
        )
    logger.info(
        "Single attachment retry enqueued: job=%s attachment_id=%d",
        result.job_id,
        attachment_id,
    )
    return ApiResponse(
        data=PipelineTriggerData(job_id=result.job_id, run_id=result.run_id),
        message="已排入單筆重試",
    )
