"""Take the SQLite write lock before reading what a write depends on (ADR-0008).

SQLite starts a transaction at the first write, so "read, decide, write" across
two processes loses the earlier update without any error.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

WRITE_TRANSACTION_MARK = "ccas_write_transaction"
"""Key in ``Connection.info`` while the block is open (read by the test guard)."""


@asynccontextmanager
async def write_transaction(session: AsyncSession) -> AsyncIterator[None]:
    """Run the block in a ``BEGIN IMMEDIATE`` transaction and commit it.

    Everything read inside is current: the session is expired first, so
    ``session.get`` cannot return a stale loaded object. ORM objects loaded
    before the block are expired, so copy the scalars you need and reload by id
    inside it.

    Commits on success. Any exception, including cancellation, rolls back and is
    raised again. The block must not commit or roll back itself.

    Put only database work and quick local steps inside: no download, parse or
    network call, and no progress reporter call (the reporter writes with its
    own session and would wait 30 s for this lock).

    Raises:
        RuntimeError: the session has pending changes, or its connection is
            already in a transaction (which includes nesting this block).
    """
    if session.new or session.dirty or session.deleted:
        raise RuntimeError(
            "write_transaction needs a session without pending changes; "
            "commit or roll back first"
        )
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    driver = raw.driver_connection
    if driver is None or driver.in_transaction:
        raise RuntimeError(
            "write_transaction cannot start inside a transaction; "
            "commit or roll back first"
        )
    info = connection.info
    session.expire_all()
    transaction = session.get_transaction()
    try:
        await session.execute(text("BEGIN IMMEDIATE"))
        info[WRITE_TRANSACTION_MARK] = True
        yield
        if session.get_transaction() is not transaction:
            raise RuntimeError(
                "write_transaction block committed or rolled back the session itself"
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    finally:
        info.pop(WRITE_TRANSACTION_MARK, None)
