"""Pipeline 觸發 API 路由。

提供 POST /api/pipeline/trigger 將 run_pipeline() 加入 RQ 工作隊列。
"""

import logging

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from redis import Redis
from rq import Queue
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.api.agent_route import AgentQueryRoute
from ccas.api.deps import PaginationParams
from ccas.api.schemas import (
    ApiResponse,
    PaginatedResponse,
    PaginationMeta,
    PipelineRunDetail,
    PipelineRunSummary,
    PipelineTriggerData,
    PipelineTriggerRequest,
)
from ccas.config import get_settings
from ccas.pipeline.submission import (
    PipelineEnqueueError,
    RqPipelineQueue,
    submit_pipeline,
)
from ccas.services.pipeline import (
    get_pipeline_run as service_get_pipeline_run,
)
from ccas.services.pipeline import (
    list_pipeline_runs as service_list_pipeline_runs,
)
from ccas.services.pipeline import (
    pipeline_status,
)
from ccas.services.schemas import PipelineStatus
from ccas.storage.database import get_db_session
from ccas.storage.models import (
    PipelineRunStatus,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/pipeline", tags=["pipeline"], route_class=AgentQueryRoute
)

# Process-wide Redis connection (lazy singleton)；避免每次 trigger 都新建
# TCP 連線。RQ enqueue 為 sync 操作，沿用 sync client。
_redis_pool: Redis | None = None


_REDIS_TIMEOUT_SECONDS = 5.0


def get_redis_client() -> Redis:
    """回傳 process 級 Redis 連線單例（首次呼叫時建立）。"""
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = Redis.from_url(
            get_settings().redis_url,
            socket_connect_timeout=_REDIS_TIMEOUT_SECONDS,
            socket_timeout=_REDIS_TIMEOUT_SECONDS,
        )
    return _redis_pool


@router.post("/trigger", response_model=ApiResponse[PipelineTriggerData])
async def trigger_pipeline(
    body: PipelineTriggerRequest | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[PipelineTriggerData] | JSONResponse:
    """將 pipeline 加入 RQ 工作隊列，立即回傳 job ID。

    Args:
        body: 可選的 pipeline 參數（force, bank_code, year, month）。

    若 Redis 不可達導致 enqueue 失敗，會把先前建立的 QUEUED row 標記為
    FAILED（避免留下永不執行的 orphan row），並回傳 503 統一信封。
    """
    queue = Queue(connection=get_redis_client())

    request = body or PipelineTriggerRequest()
    opts = request.model_dump()
    try:
        result = await submit_pipeline(
            session, RqPipelineQueue(queue), opts, triggered_by="api"
        )
    except PipelineEnqueueError as exc:
        return JSONResponse(
            status_code=503,
            content={"success": False, "message": str(exc), "data": None},
        )

    logger.info("Pipeline job enqueued: %s (opts=%s)", result.job_id, opts)
    return ApiResponse(
        data=PipelineTriggerData(job_id=result.job_id, run_id=result.run_id),
        message="Pipeline job enqueued",
    )


@router.get("/status", response_model=ApiResponse[PipelineStatus])
async def get_pipeline_status(
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[PipelineStatus]:
    """取得最新一次 pipeline 執行狀態。"""
    projection = await pipeline_status(session)

    return ApiResponse(data=projection.payload.data)


@router.get("/runs", response_model=PaginatedResponse[PipelineRunSummary])
async def list_pipeline_runs(
    response: Response,
    status: PipelineRunStatus | None = None,
    pagination: PaginationParams = Depends(),
    session: AsyncSession = Depends(get_db_session),
) -> PaginatedResponse[PipelineRunSummary]:
    """列出最近的 pipeline 執行紀錄（page/page_size 分頁）。

    分頁參數與 /api/bills、/api/transactions 等列表一致，統一走
    ``PaginationParams``（``page``/``page_size``，預設 1/20，page_size 上限 100），
    回應採統一 ``PaginatedResponse`` 信封。為向下相容仍保留 ``X-Total-Count``
    header（未過濾的總筆數）。page < 1 或 page_size 超出 1-100 回 422。
    """
    page = await service_list_pipeline_runs(
        session,
        status=status,
        page=pagination.page,
        page_size=pagination.page_size,
    )

    total = page.total
    response.headers["X-Total-Count"] = str(total)
    return PaginatedResponse(
        data=[
            PipelineRunSummary.model_validate(run, from_attributes=True)
            for run in page.runs
        ],
        pagination=PaginationMeta(
            page=pagination.page,
            page_size=pagination.page_size,
            total=total,
            total_pages=max(
                1, (total + pagination.page_size - 1) // pagination.page_size
            ),
        ),
    )


@router.get("/runs/{run_id}", response_model=ApiResponse[PipelineRunDetail])
async def get_pipeline_run(
    run_id: str,
    session: AsyncSession = Depends(get_db_session),
) -> ApiResponse[PipelineRunDetail]:
    """取得單筆 pipeline 執行紀錄詳情。"""
    run = await service_get_pipeline_run(session, run_id)
    return ApiResponse(data=PipelineRunDetail.model_validate(run, from_attributes=True))
