"""同一時間最多一個券商對帳單收取（ADR-0008）。

機制與帳單處理執行相同（``ccas.storage.file_lock``），但使用另一把鎖，兩者互不阻擋。
取得鎖即證明沒有其他收取：此時仍標為執行中的 ``investment_runs`` 屬於已中斷的行程，
取得者先改標為失敗。

:func:`hold_broker_lock` 交出的 :class:`BrokerCollectionLease` 是「持有鎖」的憑證，
``collect_broker_statements`` 沒有它就不能呼叫。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import anyio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.file_lock import (
    RUN_LIMIT_SECONDS,
    SHORT_WAIT_SECONDS,
    WORKER_WAIT_SECONDS,
    FileLockLease,
    file_lock,
    lock_file_path,
)
from ccas.storage.models import InvestmentRun, PipelineRunStatus

logger = logging.getLogger(__name__)

__all__ = [
    "BROKER_JOB_TIMEOUT_SECONDS",
    "SHORT_WAIT_SECONDS",
    "WORKER_WAIT_SECONDS",
    "BrokerCollectionLease",
    "BrokerCollectionRunningError",
    "hold_broker_lock",
]

#: 券商收取 RQ job 的 ``job_timeout``：等待加上執行。
BROKER_JOB_TIMEOUT_SECONDS = WORKER_WAIT_SECONDS + RUN_LIMIT_SECONDS

_LOCK_FILE_NAME = "broker-collection.lock"
_LEASE_TOKEN = object()
_INTERRUPTED_MESSAGE = (
    "Broker collection was interrupted: its process ended without writing a result."
)


class BrokerCollectionRunningError(RuntimeError):
    """沒有取得券商收取鎖：另一個收取持有它，或呼叫端不再需要等待。"""


class BrokerCollectionLease(FileLockLease):
    """持有券商收取鎖的憑證；只能由 :func:`hold_broker_lock` 建立。"""

    _released_message = (
        "The broker collection lock was released; run inside hold_broker_lock()"
    )

    def __init__(self, token: object) -> None:
        if token is not _LEASE_TOKEN:
            raise TypeError("Get a BrokerCollectionLease from hold_broker_lock()")
        super().__init__()


@asynccontextmanager
async def hold_broker_lock(
    session_factory: Callable[[], AsyncSession],
    *,
    wait_seconds: float,
    keep_waiting: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[BrokerCollectionLease]:
    """取得券商收取鎖，離開區塊時釋放。

    鎖檔位於 Session 所連資料庫的旁邊。交出 lease 之前，先把仍標為執行中的紀錄
    改標為失敗。

    Args:
        session_factory: 讀寫 ``investment_runs`` 用的 Session Factory。
        wait_seconds: 等待前一個持有者的上限秒數。
        keep_waiting: 鎖被占用時詢問是否繼續等。

    Raises:
        BrokerCollectionRunningError: 沒有取得鎖。
    """
    url = session_factory().get_bind().engine.url
    path = lock_file_path(url.render_as_string(hide_password=False), _LOCK_FILE_NAME)
    async with file_lock(
        path, wait_seconds=wait_seconds, keep_waiting=keep_waiting
    ) as acquired:
        if not acquired:
            raise BrokerCollectionRunningError(
                "Another broker collection holds the lock"
            )
        lease = BrokerCollectionLease(_LEASE_TOKEN)
        # 取消中的呼叫端仍要能完成這筆寫入，之後的步驟才會記錄取消。
        with anyio.CancelScope(shield=True):
            await _close_interrupted_runs(session_factory)
        try:
            yield lease
        finally:
            lease._release()


async def _close_interrupted_runs(
    session_factory: Callable[[], AsyncSession],
) -> None:
    """將遺留的執行中紀錄改標為失敗；呼叫端必須持有鎖。"""
    async with session_factory() as session:
        result = await session.execute(
            update(InvestmentRun)
            .where(InvestmentRun.status == PipelineRunStatus.RUNNING)
            .values(
                status=PipelineRunStatus.FAILED,
                completed_at=datetime.now(UTC),
                error_message=_INTERRUPTED_MESSAGE,
            )
            .returning(InvestmentRun.id)
        )
        run_ids = list(result.scalars().all())
        await session.commit()
    if run_ids:
        logger.warning(
            "Marked interrupted broker collection runs as failed: %s",
            ", ".join(run_ids),
        )
