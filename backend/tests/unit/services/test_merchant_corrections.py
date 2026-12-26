"""商家名稱更正（ADR-0006）的領域規則，直接對 service 與記憶體 SQLite 驗證。

All merchant text here is synthetic.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.services import merchant_corrections as mc
from ccas.shared.merchants import UNREADABLE_MERCHANT_PLACEHOLDER, parsed_text_of
from ccas.shared.payment_rows import TransactionKind, classify_transaction
from ccas.storage.models import Base, Bill, Category, MerchantCorrection, Transaction

_GARBLED = "測試殘字店"
_CORRECTED = "測試商店"
_OTHER = "另一家店"


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _seed(
    session: AsyncSession, bank_code: str, merchants: list[str], amount: int = 100
) -> list[Transaction]:
    bill = Bill(
        bank_code=bank_code,
        billing_month="2026-03",
        total_amount=amount * len(merchants),
        due_date=date(2026, 4, 15),
    )
    session.add(bill)
    await session.flush()
    rows = [
        Transaction(
            bill_id=bill.id,
            trans_date=date(2026, 3, day),
            merchant=merchant,
            amount=amount,
            category="未分類",
        )
        for day, merchant in enumerate(merchants, start=1)
    ]
    session.add_all(rows)
    await session.commit()
    return rows


async def _rows(session: AsyncSession) -> list[tuple[str, str | None, str | None]]:
    session.expire_all()
    result = await session.execute(
        select(
            Transaction.merchant, Transaction.parsed_merchant, Transaction.category
        ).order_by(Transaction.id)
    )
    return [(r[0], r[1], r[2]) for r in result.all()]


class TestValidation:
    async def test_placeholder_is_rejected(self, session: AsyncSession) -> None:
        with pytest.raises(mc.CorrectionRejectedError):
            await mc.create_correction(
                session,
                bank_code="CTBC",
                parsed_text=UNREADABLE_MERCHANT_PLACEHOLDER,
                corrected_text=_CORRECTED,
            )
        assert (await session.execute(select(MerchantCorrection))).first() is None

    async def test_unchanged_text_is_rejected(self, session: AsyncSession) -> None:
        with pytest.raises(mc.CorrectionRejectedError):
            await mc.create_correction(
                session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_GARBLED
            )

    async def test_sensitive_text_is_rejected_without_echo(
        self, session: AsyncSession
    ) -> None:
        card = "4111111111111111"
        with pytest.raises(mc.CorrectionRejectedError) as exc:
            await mc.create_correction(
                session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=card
            )
        assert card not in str(exc.value)

    async def test_update_to_parsed_text_is_rejected(
        self, session: AsyncSession
    ) -> None:
        applied = await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )
        with pytest.raises(mc.CorrectionRejectedError):
            await mc.update_correction(
                session, applied.correction.id, corrected_text=_GARBLED
            )

    async def test_unknown_id_is_not_found(self, session: AsyncSession) -> None:
        with pytest.raises(mc.CorrectionNotFoundError):
            await mc.update_correction(session, 999, corrected_text=_CORRECTED)
        with pytest.raises(mc.CorrectionNotFoundError):
            await mc.delete_correction(session, 999)


class TestLifecycle:
    async def test_create_rewrites_only_that_bank_and_reclassifies(
        self, session: AsyncSession
    ) -> None:
        session.add(Category(keyword=_CORRECTED, category="餐飲"))
        await session.commit()
        await _seed(session, "CTBC", [_GARBLED, _OTHER])
        await _seed(session, "ESUN", [_GARBLED])

        applied = await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )

        assert applied.counts == mc.SyncCounts(1, 0)
        assert await _rows(session) == [
            (_CORRECTED, _GARBLED, "餐飲"),
            (_OTHER, None, "未分類"),
            (_GARBLED, None, "未分類"),
        ]

    async def test_kind_is_recalculated_from_corrected_name(
        self, session: AsyncSession
    ) -> None:
        await _seed(session, "CTBC", [_GARBLED], amount=500)
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text="帳單分期"
        )
        session.expire_all()
        txn = (await session.execute(select(Transaction))).scalar_one()
        assert txn.kind == TransactionKind.INSTALLMENT_PRINCIPAL
        assert txn.kind == classify_transaction("CTBC", "帳單分期", 500)

    async def test_manual_category_override_is_kept(
        self, session: AsyncSession
    ) -> None:
        session.add(Category(keyword=_CORRECTED, category="餐飲"))
        rows = await _seed(session, "CTBC", [_GARBLED, _GARBLED])
        rows[0].manual_category_override = True
        rows[0].category = "交通"
        await session.commit()

        applied = await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )

        assert applied.counts == mc.SyncCounts(2, 1)
        assert await _rows(session) == [
            (_CORRECTED, _GARBLED, "交通"),
            (_CORRECTED, _GARBLED, "餐飲"),
        ]

    async def test_corrections_do_not_chain(self, session: AsyncSession) -> None:
        await _seed(session, "CTBC", [_GARBLED, _CORRECTED])
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )
        second = await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_CORRECTED, corrected_text=_OTHER
        )

        assert second.counts.updated_count == 1
        assert await _rows(session) == [
            (_CORRECTED, _GARBLED, "未分類"),
            (_OTHER, _CORRECTED, "未分類"),
        ]

    async def test_update_retargets_and_delete_restores(
        self, session: AsyncSession
    ) -> None:
        await _seed(session, "CTBC", [_GARBLED])
        applied = await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )

        correction_id = applied.correction.id
        updated = await mc.update_correction(
            session, correction_id, corrected_text=_OTHER
        )
        assert updated.correction.corrected_text == _OTHER
        assert await _rows(session) == [(_OTHER, _GARBLED, "未分類")]

        reverted = await mc.delete_correction(session, correction_id)
        assert reverted == 1
        assert await _rows(session) == [(_GARBLED, None, "未分類")]
        assert (await session.execute(select(MerchantCorrection))).first() is None

    async def test_duplicate_is_rejected(self, session: AsyncSession) -> None:
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )
        with pytest.raises(mc.DuplicateCorrectionError):
            await mc.create_correction(
                session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_OTHER
            )
        other_bank = await mc.create_correction(
            session, bank_code="ESUN", parsed_text=_GARBLED, corrected_text=_OTHER
        )
        assert other_bank.correction.bank_code == "ESUN"

    async def test_raced_duplicate_is_a_typed_error_and_rolls_back(
        self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed(session, "CTBC", [_GARBLED])
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )

        async def sees_nothing(*args: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr(AsyncSession, "scalar", sees_nothing)
        with pytest.raises(mc.DuplicateCorrectionError):
            await mc.create_correction(
                session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_OTHER
            )
        monkeypatch.undo()

        assert await _rows(session) == [(_CORRECTED, _GARBLED, "未分類")]


class TestQueries:
    async def test_parsed_texts_group_and_exclude_placeholder(
        self, session: AsyncSession
    ) -> None:
        await _seed(
            session,
            "CTBC",
            [_GARBLED, _OTHER, _GARBLED, UNREADABLE_MERCHANT_PLACEHOLDER],
        )
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )

        page = await mc.list_parsed_texts(session, offset=0, limit=10)

        assert page.total == 2
        assert [
            (r.parsed_text, r.transaction_count, r.corrected_text) for r in page.rows
        ] == [
            (_GARBLED, 2, _CORRECTED),
            (_OTHER, 1, None),
        ]
        searched = await mc.list_parsed_texts(session, q="測試商", offset=0, limit=10)
        assert [r.parsed_text for r in searched.rows] == [_GARBLED]

    async def test_list_corrections_counts_applied_rows(
        self, session: AsyncSession
    ) -> None:
        await _seed(session, "CTBC", [_GARBLED, _GARBLED])
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_OTHER, corrected_text=_CORRECTED
        )

        listed = await mc.list_corrections(session)

        assert [(c.parsed_text, n) for c, n in listed] == [(_GARBLED, 2), (_OTHER, 0)]


class TestParseTime:
    async def test_load_and_correct_merchant(self, session: AsyncSession) -> None:
        await mc.create_correction(
            session, bank_code="CTBC", parsed_text=_GARBLED, corrected_text=_CORRECTED
        )
        corrections = await mc.load_corrections(session, "CTBC")

        assert mc.correct_merchant(corrections, _GARBLED) == (_CORRECTED, _GARBLED)
        assert mc.correct_merchant(corrections, _OTHER) == (_OTHER, None)
        assert await mc.load_corrections(session, "ESUN") == {}

    def test_placeholder_is_never_rewritten(self) -> None:
        corrections = {UNREADABLE_MERCHANT_PLACEHOLDER: _CORRECTED}
        assert mc.correct_merchant(corrections, UNREADABLE_MERCHANT_PLACEHOLDER) == (
            UNREADABLE_MERCHANT_PLACEHOLDER,
            None,
        )

    def test_parsed_text_of_prefers_parsed_merchant(self) -> None:
        assert parsed_text_of(_CORRECTED, _GARBLED) == _GARBLED
        assert parsed_text_of(_GARBLED, None) == _GARBLED
