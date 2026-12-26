from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ccas.ingestor.job import _fetch_active_banks
from ccas.storage.models import BankConfig, BankSettings, Base
from ccas.storage.queries import fetch_bank_names


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            db.add_all(
                [
                    BankConfig(
                        bank_code="A",
                        bank_name="Alpha",
                        gmail_filter="from:a",
                        is_active=False,
                    ),
                    BankConfig(
                        bank_code="B",
                        bank_name="Beta",
                        gmail_filter="from:b",
                        is_active=True,
                    ),
                    BankSettings(code="A", enabled=True, display_name="主卡"),
                    BankSettings(code="B", enabled=False),
                ]
            )
            await db.commit()
            yield db
    finally:
        await engine.dispose()


async def test_ingestion_honors_both_overrides(session: AsyncSession) -> None:
    assert [b.bank_code for b in await _fetch_active_banks(session)] == ["A"]


@pytest.mark.parametrize("blank", ["", " \t "])
async def test_effective_names(session: AsyncSession, blank: str) -> None:
    row = await session.get(BankSettings, "B")
    assert row
    row.display_name = blank
    assert await fetch_bank_names(session) == {"A": "主卡", "B": "Beta"}


async def test_list_banks_filters_empty_code(session: AsyncSession) -> None:
    from ccas.storage.bank_directory import list_banks

    assert await list_banks(session, "") == []


async def test_directory_update_and_merge(session: AsyncSession) -> None:
    from ccas.storage.bank_directory import list_banks, update_settings

    await update_settings(session, "A", enabled=False)
    await update_settings(session, "C", enabled=True, display_name="其他")
    banks = await list_banks(session)
    assert [(b.code, b.enabled, b.display_name) for b in banks] == [
        ("A", False, "主卡"),
        ("B", False, "Beta"),
        ("C", True, "其他"),
    ]
    assert banks[-1].config is None
