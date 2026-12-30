"""Stand-in for ``write_transaction`` in tests whose session is a mock.

A mock has no SQLite connection to lock. This keeps the part those tests assert:
the block's writes are committed when it succeeds.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any


@asynccontextmanager
async def fake_write_transaction(session: Any) -> AsyncIterator[None]:
    yield
    await session.commit()
