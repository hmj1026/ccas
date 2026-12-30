"""同一時間最多一個帳單處理執行（ADR-0008）。

執行者從開始到結束持有 SQLite 檔旁的 ``flock``。作業系統在行程結束時釋放鎖，
因此取得鎖即證明沒有其他執行：此時仍標為執行中的 ``pipeline_runs`` 屬於已中斷的
行程，取得者先改標為失敗。

:func:`hold_pipeline_lock` 交出的 :class:`PipelineRunLease` 是「持有鎖」的憑證，
``run_pipeline`` 沒有它就不能呼叫。
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings, get_settings
from ccas.errors import CcasError
from ccas.pipeline.progress import retry_on_sqlite_lock
from ccas.storage.models import (
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)

logger = logging.getLogger(__name__)

#: CLI 與 MCP 的等待上限：只用來吸收探測鎖狀態時的瞬間占用。
SHORT_WAIT_SECONDS = 2.0
#: worker 等待前一個執行結束的上限。
WORKER_WAIT_SECONDS = 20 * 60
#: 取得鎖之後，執行本身可用的時間。
RUN_LIMIT_SECONDS = 30 * 60
#: 帳單處理 RQ job 的 ``job_timeout``：等待加上執行。
PIPELINE_JOB_TIMEOUT_SECONDS = WORKER_WAIT_SECONDS + RUN_LIMIT_SECONDS

_LOCK_FILE_NAME = "pipeline-run.lock"
_POLL_SECONDS = 0.5
_LEASE_TOKEN = object()
_INTERRUPTED_MESSAGE = "帳單處理執行中斷：執行它的行程未寫入結果就已結束。"


class PipelineAlreadyRunningError(CcasError):
    """另一個帳單處理執行持有鎖。

    Args:
        run_id: 目前標為執行中的 run id；對方尚未寫入紀錄時為 ``None``。
    """

    def __init__(self, run_id: str | None) -> None:
        super().__init__(f"A pipeline run is already in progress (run_id={run_id})")
        self.run_id = run_id


class PipelineRunLease:
    """持有帳單處理執行鎖的憑證；只能由 :func:`hold_pipeline_lock` 建立。"""

    def __init__(self, token: object) -> None:
        if token is not _LEASE_TOKEN:
            raise TypeError("Get a PipelineRunLease from hold_pipeline_lock()")
        self._held = True

    def require_held(self) -> None:
        """鎖已釋放時拋出 ``RuntimeError``。"""
        if not self._held:
            raise RuntimeError(
                "The pipeline lock was released; run inside hold_pipeline_lock()"
            )

    def _release(self) -> None:
        self._held = False


def pipeline_lock_path(settings: Settings | None = None) -> Path:
    """回傳鎖檔路徑：與 ``database_url`` 指向的 SQLite 檔同一目錄。

    Raises:
        ValueError: ``database_url`` 沒有資料庫檔案（例如記憶體資料庫）。
    """
    database = make_url((settings or get_settings()).database_url).database
    if not database or database == ":memory:" or database.startswith("file:"):
        raise ValueError(
            "DATABASE_URL has no database file, so the pipeline lock has no place; "
            "use a file-backed SQLite URL"
        )
    return Path(database).with_name(_LOCK_FILE_NAME)


def is_pipeline_lock_held() -> bool:
    """不等待地探測是否有執行持有鎖；鎖檔不存在視為沒有。"""
    try:
        fd = os.open(pipeline_lock_path(), os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        # 共享鎖：與持有者衝突，但同時的多個探測彼此不衝突。
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        return False
    finally:
        os.close(fd)  # 關閉即釋放 flock


@asynccontextmanager
async def hold_pipeline_lock(
    session_factory: Callable[[], AsyncSession],
    *,
    wait_seconds: float,
) -> AsyncIterator[PipelineRunLease]:
    """取得帳單處理執行鎖，離開區塊時釋放。

    交出 lease 之前，先把仍標為執行中的紀錄改標為失敗（``interrupted``）。

    Args:
        session_factory: 讀寫 ``pipeline_runs`` 用的 Session Factory。
        wait_seconds: 等待前一個持有者的上限秒數。

    Raises:
        PipelineAlreadyRunningError: 等待逾時仍無法取得鎖。
    """
    path = pipeline_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise PipelineAlreadyRunningError(
                        await _running_run_id(session_factory)
                    ) from None
                await asyncio.sleep(min(_POLL_SECONDS, remaining))

        lease = PipelineRunLease(_LEASE_TOKEN)
        await _close_interrupted_runs(session_factory)
        try:
            yield lease
        finally:
            lease._release()
    finally:
        os.close(fd)  # 關閉即釋放 flock


async def _running_run_id(
    session_factory: Callable[[], AsyncSession],
) -> str | None:
    async with session_factory() as session:
        return await session.scalar(
            select(PipelineRun.id)
            .where(PipelineRun.status == PipelineRunStatus.RUNNING)
            .order_by(PipelineRun.started_at.desc())
            .limit(1)
        )


async def _close_interrupted_runs(
    session_factory: Callable[[], AsyncSession],
) -> None:
    """將遺留的執行中紀錄改標為失敗；呼叫端必須持有鎖。"""

    async def _write() -> list[str]:
        async with session_factory() as session:
            result = await session.execute(
                update(PipelineRun)
                .where(PipelineRun.status == PipelineRunStatus.RUNNING)
                .values(
                    status=PipelineRunStatus.FAILED,
                    terminal_reason=PipelineRunTerminalReason.INTERRUPTED,
                    completed_at=datetime.now(UTC),
                    error_message=_INTERRUPTED_MESSAGE,
                )
                .returning(PipelineRun.id)
            )
            run_ids = list(result.scalars().all())
            await session.commit()
            return run_ids

    run_ids = await retry_on_sqlite_lock(_write, op_name="close_interrupted_runs")
    if run_ids:
        logger.warning(
            "Marked interrupted pipeline runs as failed: %s", ", ".join(run_ids)
        )
