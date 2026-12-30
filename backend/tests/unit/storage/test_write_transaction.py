"""``write_transaction``: take the write lock first, then read (ADR-0008)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.storage.database import _set_sqlite_wal
from ccas.storage.models import BankConfig, Base
from ccas.storage.write_transaction import write_transaction
from tests.hang_guard import HANG_GUARD_SECONDS

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def factory(tmp_path: Path) -> AsyncIterator[Factory]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/ccas.db")
    event.listen(engine.sync_engine, "connect", _set_sqlite_wal)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _bank(code: str, name: str = "name") -> BankConfig:
    return BankConfig(bank_code=code, bank_name=name, gmail_filter="from:x")


async def _codes(factory: Factory) -> list[str]:
    async with factory() as session:
        return list(
            await session.scalars(
                select(BankConfig.bank_code).order_by(BankConfig.bank_code)
            )
        )


async def test_commits_on_success_and_reads_current_rows(factory: Factory) -> None:
    async with factory() as session, factory() as other:
        session.add(_bank("AAA", "old"))
        await session.commit()
        loaded = await session.scalar(select(BankConfig))
        assert loaded is not None
        bank_id = loaded.id

        changed = await other.get(BankConfig, bank_id)
        assert changed is not None
        changed.bank_name = "new"
        await other.commit()

        async with write_transaction(session):
            current = await session.get(BankConfig, bank_id)
            assert current is not None
            assert current.bank_name == "new"
            session.add(_bank("BBB"))

    assert await _codes(factory) == ["AAA", "BBB"]


@pytest.mark.parametrize("state", ["new", "dirty", "deleted"])
async def test_refuses_pending_changes(factory: Factory, state: str) -> None:
    async with factory() as session:
        row = _bank("AAA")
        session.add(row)
        if state != "new":
            await session.commit()
            if state == "dirty":
                row.bank_name = "changed"
            else:
                await session.delete(row)
        with pytest.raises(RuntimeError, match="write_transaction"):
            async with write_transaction(session):
                pytest.fail("must not enter")


async def test_refuses_an_open_sqlite_transaction(factory: Factory) -> None:
    async with factory() as session:
        session.add(_bank("AAA"))
        await session.flush()
        with pytest.raises(RuntimeError, match="write_transaction"):
            async with write_transaction(session):
                pytest.fail("must not enter")


async def test_refuses_nesting(factory: Factory) -> None:
    async with factory() as session:
        with pytest.raises(RuntimeError, match="write_transaction"):
            async with write_transaction(session):
                async with write_transaction(session):
                    pytest.fail("must not enter")


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_block_must_not_end_the_transaction(factory: Factory, end: str) -> None:
    async with factory() as session:
        with pytest.raises(RuntimeError, match="write_transaction"):
            async with write_transaction(session):
                await getattr(session, end)()


async def test_rolls_back_on_error(factory: Factory) -> None:
    async with factory() as session:
        with pytest.raises(LookupError):
            async with write_transaction(session):
                session.add(_bank("AAA"))
                await session.flush()
                raise LookupError("boom")
    assert await _codes(factory) == []


async def test_second_writer_waits(factory: Factory) -> None:
    inside = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        async with factory() as session:
            async with write_transaction(session):
                inside.set()
                await release.wait()
                order.append("first")

    async def second() -> None:
        async with factory() as session:
            async with write_transaction(session):
                order.append("second")

    holder = asyncio.create_task(first())
    await asyncio.wait_for(inside.wait(), HANG_GUARD_SECONDS)
    waiter = asyncio.create_task(second())
    done, _ = await asyncio.wait({waiter}, timeout=0.3)
    assert done == set()
    release.set()
    await asyncio.wait_for(asyncio.gather(holder, waiter), HANG_GUARD_SECONDS)
    assert order == ["first", "second"]


async def _assert_lock_is_free(factory: Factory) -> None:
    async with factory() as session:
        await session.execute(text("PRAGMA busy_timeout=0"))
        async with write_transaction(session):
            pass
        await session.execute(text("PRAGMA busy_timeout=30000"))


async def test_cancellation_inside_rolls_back(factory: Factory) -> None:
    inside = asyncio.Event()

    async def held() -> None:
        async with factory() as session:
            async with write_transaction(session):
                session.add(_bank("AAA"))
                await session.flush()
                inside.set()
                await asyncio.Event().wait()

    task = asyncio.create_task(held())
    await asyncio.wait_for(inside.wait(), HANG_GUARD_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _assert_lock_is_free(factory)
    assert await _codes(factory) == []


async def test_cancellation_while_waiting_leaves_no_lock(factory: Factory) -> None:
    async def waiting() -> None:
        async with factory() as session:
            async with write_transaction(session):
                pytest.fail("must not enter")

    async with factory() as holder:
        async with write_transaction(holder):
            task = asyncio.create_task(waiting())
            done, _ = await asyncio.wait({task}, timeout=0.3)
            assert done == set()
            task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, HANG_GUARD_SECONDS)
    await _assert_lock_is_free(factory)
