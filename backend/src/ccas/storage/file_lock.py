"""SQLite 檔旁的 ``flock``：帳單處理執行與券商對帳單收取共用的機制（ADR-0008）。

兩者各用自己的鎖檔與 lease 型別，互不阻擋。作業系統在持有者的行程結束時釋放鎖。
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import ClassVar

from sqlalchemy.engine import make_url

#: CLI 與 MCP 的等待上限：只用來吸收探測鎖狀態時的瞬間占用。
SHORT_WAIT_SECONDS = 2.0
#: worker 等待前一個持有者結束的上限。
WORKER_WAIT_SECONDS = 20 * 60
#: 取得鎖之後，執行本身可用的時間。
RUN_LIMIT_SECONDS = 30 * 60

_POLL_SECONDS = 0.5


class FileLockLease:
    """持有某一把鎖的憑證；子類別決定是哪一把，建立方式由子類別限制。"""

    _released_message: ClassVar[str]

    def __init__(self) -> None:
        self._held = True

    def require_held(self) -> None:
        """鎖已釋放時拋出 ``RuntimeError``。"""
        if not self._held:
            raise RuntimeError(self._released_message)

    def _release(self) -> None:
        self._held = False


def lock_file_path(database_url: str, file_name: str) -> Path:
    """回傳鎖檔路徑：與 ``database_url`` 指向的 SQLite 檔同一目錄。

    Raises:
        ValueError: ``database_url`` 沒有資料庫檔案（例如記憶體資料庫）。
    """
    database = make_url(database_url).database
    if not database or database == ":memory:" or database.startswith("file:"):
        raise ValueError(
            f"DATABASE_URL has no database file, so {file_name} has no place; "
            "use a file-backed SQLite URL"
        )
    return Path(database).with_name(file_name)


def is_file_lock_held(path: Path) -> bool:
    """不等待地探測是否有人持有鎖；鎖檔不存在視為沒有。"""
    try:
        fd = os.open(path, os.O_RDWR)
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
async def file_lock(
    path: Path,
    *,
    wait_seconds: float,
    keep_waiting: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[bool]:
    """嘗試取得鎖並交出是否取得；取得者離開區塊時釋放。

    Args:
        path: 鎖檔路徑。
        wait_seconds: 等待前一個持有者的上限秒數。
        keep_waiting: 鎖被占用時詢問是否繼續等；回傳 ``False`` 即放棄。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        acquired = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                if keep_waiting is not None and not await keep_waiting():
                    break
                await asyncio.sleep(min(_POLL_SECONDS, remaining))
        yield acquired
    finally:
        os.close(fd)  # 關閉即釋放 flock
