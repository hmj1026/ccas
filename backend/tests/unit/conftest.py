"""單元測試共用 Fixtures。

資料庫測試使用獨立的記憶體 SQLite。
"""

from collections.abc import AsyncIterator, Generator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.config import get_settings
from ccas.messaging import TelegramRejectedError
from ccas.storage.models import Base


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Provide required Settings env vars for all unit tests.

    Prevents ValidationError when Settings fields telegram_bot_token,
    telegram_chat_id, or api_token are not set in the test environment.
    Individual tests may override these values via their own monkeypatch calls.
    """
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-bot-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456789")
    monkeypatch.setenv("API_TOKEN", "test-api-token")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class FakeTransport:
    """Outbox 測試用 transport：記錄送出的訊息；可設定前 N 次呼叫失敗。"""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.sent: list[str] = []
        self._fail_times = fail_times

    async def __call__(self, text: str) -> None:
        if self._fail_times > 0:
            self._fail_times -= 1
            raise TelegramRejectedError("telegram down")
        self.sent.append(text)


@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()
