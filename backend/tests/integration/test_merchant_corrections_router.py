"""Integration tests for ``/api/merchant-corrections`` (merchant corrections, ADR-0006).

All merchant text here is synthetic.
"""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.classifier.job import run_classify_job
from ccas.storage.models import Bill, Category, MerchantCorrection, Transaction
from tests.integration.conftest import auth_headers

_URL = "/api/merchant-corrections"
_GARBLED = "測試殘字店"
_CORRECTED = "測試商店"
_OTHER = "另一家店"
_PLACEHOLDER = "商家名稱無法辨識"


async def _seed_bill(
    session: AsyncSession, bank_code: str, merchants: list[str]
) -> list[Transaction]:
    bill = Bill(
        bank_code=bank_code,
        billing_month="2026-03",
        total_amount=100 * len(merchants),
        due_date=date(2026, 4, 15),
    )
    session.add(bill)
    await session.flush()
    rows = [
        Transaction(
            bill_id=bill.id,
            trans_date=date(2026, 3, day),
            merchant=merchant,
            amount=100,
            category="未分類",
        )
        for day, merchant in enumerate(merchants, start=1)
    ]
    session.add_all(rows)
    await session.commit()
    return rows


async def _seed_keyword(session: AsyncSession, keyword: str, category: str) -> None:
    session.add(Category(keyword=keyword, category=category))
    await session.commit()


async def _rows(session: AsyncSession) -> list[tuple[str, str | None, str | None]]:
    session.expire_all()
    result = await session.execute(
        select(
            Transaction.merchant, Transaction.parsed_merchant, Transaction.category
        ).order_by(Transaction.id)
    )
    return [(row[0], row[1], row[2]) for row in result.all()]


async def _create(
    client: AsyncClient, parsed_text: str, corrected_text: str, bank_code: str = "CTBC"
):
    return await client.post(
        _URL,
        json={
            "bank_code": bank_code,
            "parsed_text": parsed_text,
            "corrected_text": corrected_text,
        },
        headers=auth_headers(),
    )


class TestParsedTexts:
    async def test_groups_by_bank_and_parsed_text_with_counts(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_GARBLED, _OTHER, _GARBLED, _PLACEHOLDER])
        await _seed_bill(db_session, "ESUN", [_GARBLED])

        resp = await client.get(
            f"{_URL}/texts", params={"bank_code": "CTBC"}, headers=auth_headers()
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["data"] == [
            {
                "bank_code": "CTBC",
                "parsed_text": _GARBLED,
                "transaction_count": 2,
                "corrected_text": None,
                "correction_id": None,
            },
            {
                "bank_code": "CTBC",
                "parsed_text": _OTHER,
                "transaction_count": 1,
                "corrected_text": None,
                "correction_id": None,
            },
        ]
        assert body["pagination"]["total"] == 2

    async def test_search_matches_parsed_text_or_current_merchant(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_GARBLED, _OTHER])
        await _seed_bill(db_session, "ESUN", [_GARBLED])
        created = await _create(client, _GARBLED, _CORRECTED)
        assert created.status_code == 201

        by_parsed = await client.get(
            f"{_URL}/texts", params={"q": "殘字"}, headers=auth_headers()
        )
        by_current = await client.get(
            f"{_URL}/texts", params={"q": "商店"}, headers=auth_headers()
        )

        assert [
            (item["bank_code"], item["parsed_text"], item["corrected_text"])
            for item in by_parsed.json()["data"]
        ] == [("CTBC", _GARBLED, _CORRECTED), ("ESUN", _GARBLED, None)]
        current = by_current.json()["data"]
        assert [(item["bank_code"], item["parsed_text"]) for item in current] == [
            ("CTBC", _GARBLED)
        ]
        assert current[0]["correction_id"] == created.json()["data"]["correction"]["id"]

    async def test_search_needs_two_characters(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await client.get(
            f"{_URL}/texts", params={"q": "店"}, headers=auth_headers()
        )
        assert resp.status_code == 422


class TestApplyAndRemember:
    async def test_post_updates_rows_and_reclassifies(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_keyword(db_session, _CORRECTED, "餐飲")
        await _seed_bill(db_session, "CTBC", [_GARBLED, _OTHER, _GARBLED])
        await _seed_bill(db_session, "ESUN", [_GARBLED])

        resp = await _create(client, _GARBLED, _CORRECTED)

        assert resp.status_code == 201
        data = resp.json()["data"]
        assert data["updated_count"] == 2
        assert data["manual_category_kept_count"] == 0
        assert data["correction"]["bank_code"] == "CTBC"
        assert data["correction"]["parsed_text"] == _GARBLED
        assert data["correction"]["corrected_text"] == _CORRECTED
        assert data["correction"]["transaction_count"] == 2
        assert await _rows(db_session) == [
            (_CORRECTED, _GARBLED, "餐飲"),
            (_OTHER, None, "未分類"),
            (_CORRECTED, _GARBLED, "餐飲"),
            (_GARBLED, None, "未分類"),
        ]
        stored = (await db_session.execute(select(MerchantCorrection))).scalar_one()
        assert (stored.bank_code, stored.parsed_text, stored.corrected_text) == (
            "CTBC",
            _GARBLED,
            _CORRECTED,
        )

    async def test_post_strips_surrounding_whitespace_of_corrected_text(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await _create(client, _GARBLED, f"  {_CORRECTED}  ")

        assert resp.status_code == 201
        assert resp.json()["data"]["correction"]["corrected_text"] == _CORRECTED

    async def test_text_without_rows_can_be_corrected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await _create(client, _GARBLED, _CORRECTED)

        assert resp.status_code == 201
        assert resp.json()["data"]["updated_count"] == 0

    async def test_manual_category_override_keeps_its_category(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_keyword(db_session, _CORRECTED, "餐飲")
        rows = await _seed_bill(db_session, "CTBC", [_GARBLED, _GARBLED])
        rows[0].manual_category_override = True
        rows[0].category = "交通"
        await db_session.commit()

        resp = await _create(client, _GARBLED, _CORRECTED)

        data = resp.json()["data"]
        assert data["updated_count"] == 2
        assert data["manual_category_kept_count"] == 1
        assert await _rows(db_session) == [
            (_CORRECTED, _GARBLED, "交通"),
            (_CORRECTED, _GARBLED, "餐飲"),
        ]
        overrides = (
            await db_session.execute(
                select(Transaction.manual_category_override).order_by(Transaction.id)
            )
        ).scalars()
        assert list(overrides) == [True, False]

    async def test_classify_stage_reaches_the_same_category(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_keyword(db_session, _CORRECTED, "餐飲")
        await _seed_bill(db_session, "CTBC", [_GARBLED])
        await _create(client, _GARBLED, _CORRECTED)
        applied = await _rows(db_session)
        # A forced re-parse writes the corrected row with no category; the
        # classify stage then decides from the corrected merchant.
        txn = (await db_session.execute(select(Transaction))).scalar_one()
        txn.category = None
        await db_session.commit()

        await run_classify_job(db_session)

        assert await _rows(db_session) == applied == [(_CORRECTED, _GARBLED, "餐飲")]

    async def test_top_merchants_groups_under_the_corrected_name(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_GARBLED, _CORRECTED])
        await _create(client, _GARBLED, _CORRECTED)

        resp = await client.get("/api/analytics/top-merchants", headers=auth_headers())

        assert resp.status_code == 200
        assert resp.json()["data"] == [
            {"merchant": _CORRECTED, "total": 200, "count": 2}
        ]

    async def test_list_returns_corrections_with_current_row_count(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_GARBLED, _GARBLED, _OTHER])
        await _create(client, _GARBLED, _CORRECTED)
        await _create(client, "沒有交易的字", "某商店")

        resp = await client.get(_URL, headers=auth_headers())

        assert resp.status_code == 200
        assert [
            (item["parsed_text"], item["corrected_text"], item["transaction_count"])
            for item in resp.json()["data"]
        ] == [(_GARBLED, _CORRECTED, 2), ("沒有交易的字", "某商店", 0)]


class TestUpdateAndDelete:
    async def test_put_retargets_corrected_rows(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_keyword(db_session, "第三商店", "購物")
        await _seed_bill(db_session, "CTBC", [_GARBLED, _OTHER])
        created = await _create(client, _GARBLED, _CORRECTED)
        correction_id = created.json()["data"]["correction"]["id"]

        resp = await client.put(
            f"{_URL}/{correction_id}",
            json={"corrected_text": "第三商店"},
            headers=auth_headers(),
        )

        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["updated_count"] == 1
        assert data["correction"]["corrected_text"] == "第三商店"
        assert await _rows(db_session) == [
            ("第三商店", _GARBLED, "購物"),
            (_OTHER, None, "未分類"),
        ]

    async def test_delete_reverts_rows_to_parsed_text(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_keyword(db_session, _CORRECTED, "餐飲")
        await _seed_bill(db_session, "CTBC", [_GARBLED, _OTHER])
        created = await _create(client, _GARBLED, _CORRECTED)
        correction_id = created.json()["data"]["correction"]["id"]

        resp = await client.delete(f"{_URL}/{correction_id}", headers=auth_headers())

        assert resp.status_code == 200
        assert resp.json()["data"] == {"id": correction_id, "reverted_count": 1}
        assert await _rows(db_session) == [
            (_GARBLED, None, "未分類"),
            (_OTHER, None, "未分類"),
        ]
        remaining = (await db_session.execute(select(MerchantCorrection))).all()
        assert remaining == []

    async def test_corrections_do_not_chain(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", ["甲字", "乙字"])
        first = await _create(client, "甲字", "乙字")
        second = await _create(client, "乙字", "丙字")

        assert first.status_code == 201
        assert second.status_code == 201
        assert second.json()["data"]["updated_count"] == 1
        assert await _rows(db_session) == [
            ("乙字", "甲字", "未分類"),
            ("丙字", "乙字", "未分類"),
        ]

    async def test_unknown_id_is_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        put = await client.put(
            f"{_URL}/999", json={"corrected_text": "某商店"}, headers=auth_headers()
        )
        delete = await client.delete(f"{_URL}/999", headers=auth_headers())

        assert put.status_code == 404
        assert delete.status_code == 404


class TestRejections:
    async def test_blank_corrected_text_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        for blank in ("", "   "):
            resp = await _create(client, _GARBLED, blank)
            assert resp.status_code == 422

    async def test_unchanged_text_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_GARBLED])

        resp = await _create(client, _GARBLED, _GARBLED)

        assert resp.status_code == 422
        assert resp.json()["success"] is False
        assert await _rows(db_session) == [(_GARBLED, None, "未分類")]

    async def test_put_to_the_parsed_text_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        created = await _create(client, _GARBLED, _CORRECTED)
        correction_id = created.json()["data"]["correction"]["id"]

        resp = await client.put(
            f"{_URL}/{correction_id}",
            json={"corrected_text": _GARBLED},
            headers=auth_headers(),
        )

        assert resp.status_code == 422

    async def test_unreadable_placeholder_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_bill(db_session, "CTBC", [_PLACEHOLDER])

        resp = await _create(client, _PLACEHOLDER, _CORRECTED)

        assert resp.status_code == 422
        assert await _rows(db_session) == [(_PLACEHOLDER, None, "未分類")]

    async def test_sensitive_corrected_text_is_422_without_echoing_it(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        # A full card number in a merchant would make the transactions page
        # refuse every page it appears on.
        pan_like = "測試 4111 1111 1111 1111"
        await _seed_bill(db_session, "CTBC", [_GARBLED])

        created = await _create(client, _GARBLED, pan_like)
        ok = await _create(client, _GARBLED, _CORRECTED)
        put = await client.put(
            f"{_URL}/{ok.json()['data']['correction']['id']}",
            json={"corrected_text": pan_like},
            headers=auth_headers(),
        )

        assert created.status_code == 422
        assert "4111" not in created.json()["message"]
        assert put.status_code == 422
        assert await _rows(db_session) == [(_CORRECTED, _GARBLED, "未分類")]

    async def test_duplicate_bank_and_parsed_text_is_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _create(client, _GARBLED, _CORRECTED)

        same_bank = await _create(client, _GARBLED, "別的商店")
        other_bank = await _create(client, _GARBLED, "別的商店", bank_code="ESUN")

        assert same_bank.status_code == 422
        assert "merchant_corrections" not in same_bank.json()["message"]
        assert other_bank.status_code == 201

    async def test_duplicate_that_slips_past_the_check_is_still_422(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Two requests can both pass the existence check; the second then hits
        # the unique constraint. Stand in for that by blinding the check.
        await _create(client, _GARBLED, _CORRECTED)

        async def sees_nothing(*args: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr(AsyncSession, "scalar", sees_nothing)

        raced = await _create(client, _GARBLED, "別的商店")

        assert raced.status_code == 422
        assert "merchant_corrections" not in raced.json()["message"]

    async def test_requires_a_token(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        responses = [
            await client.get(f"{_URL}/texts"),
            await client.get(_URL),
            await client.post(
                _URL,
                json={
                    "bank_code": "CTBC",
                    "parsed_text": _GARBLED,
                    "corrected_text": _CORRECTED,
                },
            ),
            await client.put(f"{_URL}/1", json={"corrected_text": _CORRECTED}),
            await client.delete(f"{_URL}/1"),
        ]

        assert [resp.status_code for resp in responses] == [401] * 5
