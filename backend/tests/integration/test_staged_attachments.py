"""Staged Attachments API 整合測試。

驗證：
- 未認證拒絕（401）
- status 逗號過濾（fetch_expired / failed / parse_failed）
- bank_code 過濾
- 排序為 message_date DESC, id DESC
- 回應不含內部欄位（staged_path / gmail_attachment_id / gmail_part_id）
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.pipeline.run_lock import hold_pipeline_lock
from ccas.storage.models import BankConfig, PipelineRun, StagedAttachment
from tests.integration.conftest import auth_headers


async def _seed_attachments(session: AsyncSession) -> None:
    session.add(
        BankConfig(bank_code="FUBON", bank_name="富邦", gmail_filter="from:fubon")
    )
    session.add(
        BankConfig(bank_code="CTBC", bank_name="中國信託", gmail_filter="from:ctbc")
    )

    session.add_all(
        [
            StagedAttachment(
                bank_code="FUBON",
                gmail_message_id="m-fubon-expired",
                gmail_attachment_id="a-1",
                message_date=datetime(2026, 3, 15),
                original_filename="fubon-2026-03.pdf",
                staged_path=None,
                status="fetch_expired",
                error_reason="fetch_expired: 富邦 email 下載連結已失效",
                source_type="web_fetch",
            ),
            StagedAttachment(
                bank_code="FUBON",
                gmail_message_id="m-fubon-parsed",
                gmail_attachment_id="a-2",
                message_date=datetime(2026, 4, 1),
                original_filename="fubon-2026-04.pdf",
                staged_path="/data/staging/FUBON/ok.pdf",
                status="parsed",
                error_reason=None,
                source_type="web_fetch",
            ),
            StagedAttachment(
                bank_code="CTBC",
                gmail_message_id="m-ctbc-failed",
                gmail_attachment_id="a-3",
                message_date=datetime(2026, 2, 20),
                original_filename="ctbc-2026-02.pdf",
                staged_path=None,
                status="failed",
                error_reason="download_error",
                source_type="attachment",
            ),
            StagedAttachment(
                bank_code="CTBC",
                gmail_message_id="m-ctbc-parsefail",
                gmail_attachment_id="a-4",
                message_date=datetime(2026, 3, 20),
                original_filename="ctbc-2026-03.pdf",
                staged_path=None,
                status="parse_failed",
                error_reason="ParseError: unexpected format",
                source_type="attachment",
            ),
            StagedAttachment(
                bank_code="FUBON",
                gmail_message_id="m-fubon-decryptfail",
                gmail_attachment_id="a-5",
                message_date=datetime(2026, 4, 10),
                original_filename="fubon-2026-04b.pdf",
                staged_path="/data/staging/FUBON/locked.pdf",
                status="decrypt_failed",
                error_reason="DecryptError: no password matched",
                source_type="attachment",
            ),
            StagedAttachment(
                bank_code="FUBON",
                gmail_message_id="m-fubon-manual",
                gmail_attachment_id="a-6",
                message_date=datetime(2026, 4, 15),
                original_filename="fubon-2026-04c.pdf",
                staged_path="/data/staging/FUBON/manual.pdf",
                status="manual_review_needed",
                error_reason="stuck in decrypted over retention window",
                source_type="attachment",
            ),
        ]
    )
    await session.commit()


async def test_requires_auth(client: AsyncClient, db_session: AsyncSession):
    await _seed_attachments(db_session)
    resp = await client.get("/api/staged-attachments")
    assert resp.status_code == 401


async def test_list_all_sorted_by_date_desc(
    client: AsyncClient, db_session: AsyncSession
):
    await _seed_attachments(db_session)
    resp = await client.get("/api/staged-attachments", headers=auth_headers())
    assert resp.status_code == 200
    payload = resp.json()
    data = payload["data"]
    assert payload["pagination"]["total"] == 6
    # 最新 message_date 在前
    dates = [item["message_date"] for item in data]
    assert dates == sorted(dates, reverse=True)


async def test_status_filter_csv(client: AsyncClient, db_session: AsyncSession):
    await _seed_attachments(db_session)
    resp = await client.get(
        "/api/staged-attachments?status=fetch_expired,failed,parse_failed",
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    statuses = {item["status"] for item in data}
    assert statuses == {"fetch_expired", "failed", "parse_failed"}
    # parsed 不應出現
    assert all(item["status"] != "parsed" for item in data)


async def test_status_filter_single(client: AsyncClient, db_session: AsyncSession):
    await _seed_attachments(db_session)
    resp = await client.get(
        "/api/staged-attachments?status=fetch_expired", headers=auth_headers()
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 1
    assert data[0]["status"] == "fetch_expired"
    assert data[0]["bank_code"] == "FUBON"
    assert data[0]["bank_name"] == "富邦"


async def test_status_filter_decrypt_failed_and_manual_review(
    client: AsyncClient, db_session: AsyncSession
):
    """先前缺漏的兩個 status（decrypt_failed / manual_review_needed）應可過濾。"""
    await _seed_attachments(db_session)
    resp = await client.get(
        "/api/staged-attachments?status=decrypt_failed,manual_review_needed",
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["pagination"]["total"] == 2
    statuses = {item["status"] for item in payload["data"]}
    assert statuses == {"decrypt_failed", "manual_review_needed"}


async def test_bank_code_filter(client: AsyncClient, db_session: AsyncSession):
    await _seed_attachments(db_session)
    resp = await client.get(
        "/api/staged-attachments?bank_code=CTBC", headers=auth_headers()
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 2
    assert all(item["bank_code"] == "CTBC" for item in data)


async def test_response_excludes_internal_fields(
    client: AsyncClient, db_session: AsyncSession
):
    await _seed_attachments(db_session)
    resp = await client.get(
        "/api/staged-attachments?status=fetch_expired", headers=auth_headers()
    )
    assert resp.status_code == 200
    item = resp.json()["data"][0]
    # 不應洩漏檔案系統路徑 / Gmail 內部識別
    assert "staged_path" not in item
    assert "gmail_attachment_id" not in item
    assert "gmail_part_id" not in item
    assert "gmail_message_id" not in item


async def test_invalid_status_returns_422_and_bank_code_normalized(
    client: AsyncClient, db_session: AsyncSession
):
    """P1-4: 未知 status 應回 422（不靜默查全表）；bank_code 走 normalize_bank_code。"""
    await _seed_attachments(db_session)

    for bad_status in ("not_a_real_status", "failed,bogus"):
        resp = await client.get(
            f"/api/staged-attachments?status={bad_status}",
            headers=auth_headers(),
        )
        assert resp.status_code == 422

    # Lowercase bank_code normalized to CTBC
    resp_ok = await client.get(
        "/api/staged-attachments?bank_code=ctbc", headers=auth_headers()
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["pagination"]["total"] == 2

    # Invalid bank_code rejected with 422
    resp_bad_bank = await client.get(
        "/api/staged-attachments?bank_code=bad!code", headers=auth_headers()
    )
    assert resp_bad_bank.status_code == 422


BASE = "/api/staged-attachments"


async def _items(client):
    return {
        r["id"]: r
        for r in (await client.get(BASE, headers=auth_headers())).json()["data"]
    }


async def _bulk(client, action, ids):
    return await client.post(
        f"{BASE}/{action}", json={"ids": ids}, headers=auth_headers()
    )


async def test_ignore_and_restore_many(client, db_session):
    await _seed_attachments(db_session)
    for action, state in [("ignore", "ignored"), ("restore", "active")]:
        response = await _bulk(client, action, [1, 3])
        assert response.status_code == 200 and response.json()["data"]["updated"] == 2
        items = await _items(client)
        for key in (1, 3):
            assert items[key]["attention"] == state
            assert bool(items[key]["ignored_at"]) == (action == "ignore")


async def test_ignore_is_idempotent(client, db_session):
    await _seed_attachments(db_session)
    await _bulk(client, "ignore", [3])
    stamp = (await _items(client))[3]["ignored_at"]
    assert (await _bulk(client, "ignore", [3])).json()["data"]["updated"] == 0
    assert stamp and stamp == (await _items(client))[3]["ignored_at"]


async def test_ignore_unknown_id_is_404_and_changes_nothing(client, db_session):
    await _seed_attachments(db_session)
    assert (await _bulk(client, "ignore", [3, 99])).status_code == 404
    assert (await _items(client))[3]["ignored_at"] is None


async def test_ignore_non_attention_status_is_409_and_changes_nothing(
    client, db_session
):
    await _seed_attachments(db_session)
    assert (await _bulk(client, "ignore", [3, 2])).status_code == 409
    assert (await _items(client))[3]["ignored_at"] is None


async def test_ignore_validates_body(client):
    for body in [
        {"ids": []},
        {"ids": list(range(1, 102))},
        {"ids": [0]},
        {"ids": [1], "other": 1},
    ]:
        assert (
            await client.post(BASE + "/ignore", json=body, headers=auth_headers())
        ).status_code == 422


async def test_ignore_restore_retry_require_auth(client):
    for suffix in ("ignore", "restore", "1/retry"):
        assert (
            await client.post(f"{BASE}/{suffix}", json={"ids": [1]})
        ).status_code == 401


async def test_list_reports_superseded_lookback_and_retryable(
    client, db_session, monkeypatch
):
    from datetime import date

    from ccas.api.routers import staged_attachments as router
    from ccas.storage.models import Bill
    from tests.conftest import build_test_settings

    monkeypatch.setattr(
        router, "get_settings", lambda: build_test_settings(ingest_lookback_days=120)
    )
    monkeypatch.setattr(router, "_today", lambda: date(2026, 12, 30))
    await _seed_attachments(db_session)
    recent, parsed, old = [await db_session.get(StagedAttachment, i) for i in (1, 2, 5)]
    recent.message_date = datetime(2026, 12, 10)
    parsed.message_date = datetime(2026, 12, 9)
    old.message_date = datetime(2026, 5, 1)
    for row in (recent, old):
        row.status = "fetch_credentials_missing"
        row.source_type = "web_fetch"
        row.staged_path = None
    bill = Bill(
        bank_code="FUBON",
        billing_month="2026-12",
        file_path=parsed.staged_path,
        total_amount=100,
    )
    db_session.add(bill)
    await db_session.commit()
    items = await _items(client)
    assert items[1]["attention"] == "superseded" and not items[1]["outside_lookback"]
    assert items[1]["superseded_by"] == {"bill_id": bill.id, "billing_month": "2026-12"}
    assert items[5]["attention"] == "active" and items[5]["superseded_by"] is None
    assert items[5]["outside_lookback"] and items[5]["retryable"]


@pytest.fixture
async def retry_queue(db_session, monkeypatch):
    await _seed_attachments(db_session)
    queue = MagicMock()
    queue.enqueue.return_value.id = "retry-job"
    monkeypatch.setattr(
        "ccas.api.routers.staged_attachments.get_redis_client", MagicMock()
    )
    monkeypatch.setattr(
        "ccas.api.routers.staged_attachments.Queue", MagicMock(return_value=queue)
    )
    return queue


async def _retry(client, key=3):
    return await client.post(f"{BASE}/{key}/retry", headers=auth_headers())


async def test_retry_enqueues_single_attachment_run(client, db_session, retry_queue):
    response = await _retry(client)
    assert response.status_code == 202
    run = (await db_session.scalars(select(PipelineRun))).one()
    assert response.json()["data"] == {"job_id": "retry-job", "run_id": run.id}
    assert run.status == "queued" and run.triggered_by == "api"
    assert run.params == {
        "force": False,
        "bank_code": "CTBC",
        "year": None,
        "month": None,
        "from_stage": None,
        "to_stage": None,
        "attachment_id": 3,
    }
    retry_queue.enqueue.assert_called_once()
    assert retry_queue.enqueue.call_args.args[1] == run.params


async def test_retry_unknown_id_is_404(client, retry_queue):
    assert (await _retry(client, 99)).status_code == 404
    retry_queue.enqueue.assert_not_called()


async def test_retry_rejects_ignored(client, retry_queue):
    await _bulk(client, "ignore", [3])
    assert (await _retry(client)).status_code == 409
    retry_queue.enqueue.assert_not_called()


@pytest.mark.parametrize("key", [1, 2])
async def test_retry_rejects_unsupported_status(client, retry_queue, key):
    assert (await _retry(client, key)).status_code == 409
    retry_queue.enqueue.assert_not_called()


def _running_run() -> PipelineRun:
    return PipelineRun(
        id="r",
        job_id="r",
        triggered_by="api",
        status="running",
        params={},
        stage_summary=[],
    )


async def test_retry_rejects_when_pipeline_active(client, db_session, retry_queue):
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with hold_pipeline_lock(factory, wait_seconds=0):
        db_session.add(_running_run())
        await db_session.commit()
        assert (await _retry(client)).status_code == 409
    retry_queue.enqueue.assert_not_called()


async def test_retry_is_not_blocked_by_a_left_over_running_row(
    client, db_session, retry_queue
):
    db_session.add(_running_run())
    await db_session.commit()
    assert (await _retry(client)).status_code == 202
    retry_queue.enqueue.assert_called_once()


async def test_retry_enqueue_failure_returns_503(client, db_session, retry_queue):
    retry_queue.enqueue.side_effect = RedisError("offline")
    response = await _retry(client)
    assert response.status_code == 503
    body = response.json()
    assert (
        body == {"success": False, "message": body["message"], "data": None}
        and body["message"]
    )
    assert (await db_session.scalars(select(PipelineRun))).one().status == "failed"


async def test_list_places_ignored_rows_after_pending_rows(client, db_session):
    db_session.add(
        BankConfig(bank_code="CTBC", bank_name="中國信託", gmail_filter="from:ctbc")
    )
    rows = [
        StagedAttachment(
            bank_code="CTBC",
            gmail_message_id=f"ign-{i}",
            gmail_attachment_id=f"a-ign-{i}",
            message_date=datetime(2026, 6, 10 + i),
            original_filename=f"ignored-{i}.pdf",
            status="parse_failed",
            source_type="attachment",
            ignored_at=datetime(2026, 12, 30),
        )
        for i in range(3)
    ] + [
        StagedAttachment(
            bank_code="CTBC",
            gmail_message_id=f"act-{i}",
            gmail_attachment_id=f"a-act-{i}",
            message_date=datetime(2026, 5, 1 + i),
            original_filename=f"active-{i}.pdf",
            status="parse_failed",
            source_type="attachment",
        )
        for i in range(2)
    ]
    db_session.add_all(rows)
    await db_session.commit()

    page1 = (
        await client.get(f"{BASE}?page=1&page_size=2", headers=auth_headers())
    ).json()["data"]
    page2 = (
        await client.get(f"{BASE}?page=2&page_size=2", headers=auth_headers())
    ).json()["data"]
    page3 = (
        await client.get(f"{BASE}?page=3&page_size=2", headers=auth_headers())
    ).json()["data"]

    assert [item["original_filename"] for item in page1] == [
        "active-1.pdf",
        "active-0.pdf",
    ]
    assert [item["original_filename"] for item in page2] == [
        "ignored-2.pdf",
        "ignored-1.pdf",
    ]
    assert [item["original_filename"] for item in page3] == ["ignored-0.pdf"]
