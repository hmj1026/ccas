"""Unit tests for query pushdown and dup_ordinal invariance in agent_queries."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import date

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ccas.storage.agent_queries import query_transactions_query
from ccas.storage.models import Base, Bill, Transaction


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def test_query_transactions_pushes_bill_filters_and_preserves_dup_ordinal(
    session: AsyncSession,
) -> None:
    bill_target = Bill(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=200,
        due_date=date(2026, 4, 15),
    )
    bill_other = Bill(
        bank_code="ESUN",
        billing_month="2026-04",
        total_amount=100,
        due_date=date(2026, 5, 15),
    )
    session.add_all([bill_target, bill_other])
    await session.flush()

    # Two identical transactions on the same bill, with different categories
    # (e.g., manual override on #2): filtering by category must keep #2's
    # dup_ordinal == 2 while month/bank_code are pushed inside the subquery.
    session.add_all(
        [
            Transaction(
                bill_id=bill_target.id,
                trans_date=date(2026, 3, 10),
                merchant="星巴克",
                amount=100,
                currency="TWD",
                category="餐飲",
            ),
            Transaction(
                bill_id=bill_target.id,
                trans_date=date(2026, 3, 10),
                merchant="星巴克",
                amount=100,
                currency="TWD",
                category="交際",
            ),
            Transaction(
                bill_id=bill_other.id,
                trans_date=date(2026, 4, 10),
                merchant="星巴克",
                amount=100,
                currency="TWD",
                category="交際",
            ),
        ]
    )
    await session.commit()

    executed_sql: list[str] = []
    sync_engine = session.bind.sync_engine  # type: ignore[union-attr]

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, *_args):
        executed_sql.append(statement)

    try:
        rows, total, _pages, _has_next = await query_transactions_query(
            session,
            month="2026-03",
            bank_code="CTBC",
            category="交際",
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture)

    assert total == 1
    assert len(rows) == 1
    assert rows[0].dup_ordinal == 2

    # Confirm month and bank_code predicates are inside the txn_ord subquery
    # (before ") AS txn_ord"), while category remains on the outer query.
    page_sql = executed_sql[-1]
    inner_sql, outer_sql = page_sql.split("AS txn_ord", maxsplit=1)
    assert "bills.billing_month =" in inner_sql
    assert "bills.bank_code =" in inner_sql
    assert "txn_ord.category =" in outer_sql
