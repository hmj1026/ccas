import logging
from datetime import UTC, date, datetime, timedelta

import pytest

from ccas.services import staged_attachments as service
from ccas.storage.models import Bill, StagedAttachment

NOW = datetime(2026, 3, 15)


def _row(mid="w", status="failed", path=None, bank="FUBON", days=0):
    return StagedAttachment(
        bank_code=bank,
        gmail_message_id=mid,
        gmail_attachment_id=mid,
        original_filename=mid + ".pdf",
        source_type="web_fetch",
        status=status,
        staged_path=path,
        message_date=NOW - timedelta(days=days),
    )


async def _pair(session, days=3, bank="FUBON", *, with_bill=True):
    w = _row()
    parsed = _row("p", "parsed", "FUBON/a.pdf", bank, days)
    bill = Bill(
        bank_code=bank,
        billing_month="2026-03",
        file_path=parsed.staged_path,
        total_amount=100,
    )
    session.add_all([w, parsed])
    if with_bill:
        session.add(bill)
    await session.commit()
    return w, bill


async def test_web_fetch_row_superseded_by_single_nearby_parsed_bill(db_session):
    w, b = await _pair(db_session)
    assert await service.find_superseding_bills(db_session, [w]) == {
        w.id: service.SupersedingBill(b.id, "2026-03")
    }


async def test_superseded_at_exactly_seven_days(db_session):
    w, b = await _pair(db_session, 7)
    assert (await service.find_superseding_bills(db_session, [w]))[w.id].bill_id == b.id


async def test_not_superseded_at_eight_days(db_session):
    w, _ = await _pair(db_session, 8)
    assert not await service.find_superseding_bills(db_session, [w])


async def test_not_superseded_when_two_bills_match(db_session, caplog):
    w, _ = await _pair(db_session)
    db_session.add_all(
        [
            _row("p2", "parsed", "b.pdf"),
            Bill(
                bank_code="FUBON",
                billing_month="2026-02",
                file_path="b.pdf",
                total_amount=1,
            ),
        ]
    )
    await db_session.flush()
    with caplog.at_level(logging.INFO):
        assert not await service.find_superseding_bills(db_session, [w])
    assert [m for m in caplog.messages if "candidates=" in m] == [
        f"被取代判定不明確，未判定：attachment_id={w.id} candidates=2"
    ]


async def test_two_parsed_rows_of_the_same_bill_still_supersede(db_session):
    w, b = await _pair(db_session)
    db_session.add(_row("p2", "parsed", b.file_path))
    await db_session.flush()
    assert (await service.find_superseding_bills(db_session, [w]))[w.id].bill_id == b.id


async def test_not_superseded_across_banks(db_session):
    w, _ = await _pair(db_session, bank="CTBC")
    assert not await service.find_superseding_bills(db_session, [w])


async def test_not_superseded_when_parsed_row_has_no_bill(db_session):
    w, _ = await _pair(db_session, with_bill=False)
    assert not await service.find_superseding_bills(db_session, [w])


async def test_attachment_source_row_is_never_superseded(db_session):
    w, _ = await _pair(db_session)
    w.source_type = "attachment"
    await db_session.commit()
    assert not await service.find_superseding_bills(db_session, [w])


async def test_web_fetch_row_with_staged_file_is_never_superseded(db_session):
    w, _ = await _pair(db_session)
    w.staged_path = "b.pdf"
    await db_session.commit()
    assert not await service.find_superseding_bills(db_session, [w])


async def test_parsed_web_fetch_row_is_never_superseded(db_session):
    w, _ = await _pair(db_session)
    w.status = "parsed"
    await db_session.commit()
    assert not await service.find_superseding_bills(db_session, [w])


async def test_superseded_handles_mixed_aware_and_naive_dates(db_session):
    w, b = await _pair(db_session)
    w.message_date = NOW.replace(tzinfo=UTC)
    await db_session.commit()
    assert (await service.find_superseding_bills(db_session, [w]))[w.id].bill_id == b.id


def test_is_outside_lookback_boundaries():
    for days, month, day, expected in [
        (0, 8, 31, False),
        (120, 9, 1, True),
        (120, 9, 2, False),
        (120, 8, 31, True),
    ]:
        assert (
            service.is_outside_lookback(
                datetime(2026, month, day), lookback_days=days, today=date(2026, 12, 30)
            )
            is expected
        )


async def test_describe_attention_precedence(db_session):
    w, _ = await _pair(db_session)
    ignored = _row("i")
    ignored.ignored_at = NOW
    active = _row("a", days=30)
    parsed = _row("b", "parsed")
    db_session.add_all([ignored, active, parsed])
    await db_session.flush()
    info = await service.describe_attention(
        db_session, [w, ignored, active, parsed], lookback_days=120, today=NOW.date()
    )
    assert info[ignored.id].attention == "ignored" and info[ignored.id].superseded_by
    assert (
        info[w.id].attention == "superseded" and info[active.id].attention == "active"
    )
    assert info[parsed.id].attention is None and not info[parsed.id].retryable


async def test_retryable_rules(db_session):
    for status in (
        "failed",
        "parse_failed",
        "manual_review_needed",
        "decrypt_failed",
        "fetch_credentials_missing",
        "fetch_expired",
    ):
        row = _row(status, status)
        db_session.add(row)
        await db_session.flush()
        for stamp in (None, NOW):
            row.ignored_at = stamp
            await db_session.commit()
            info = await service.describe_attention(
                db_session, [row], lookback_days=0, today=NOW.date()
            )
            assert info[row.id].retryable == (
                stamp is None and status != "fetch_expired"
            )


async def test_set_ignored_marks_and_restores(db_session):
    w, _ = await _pair(db_session)
    for value in (True, False):
        assert await service.set_ignored(db_session, [w.id, w.id], ignored=value) == 1
        assert (w.ignored_at is not None) == value


async def test_set_ignored_keeps_first_timestamp(db_session):
    w, _ = await _pair(db_session)
    w.ignored_at = NOW
    await db_session.commit()
    assert await service.set_ignored(db_session, [w.id], ignored=True) == 0
    assert w.ignored_at == NOW


async def test_set_ignored_unknown_id_changes_nothing(db_session):
    w, _ = await _pair(db_session)
    with pytest.raises(service.AttachmentsNotFoundError) as exc:
        await service.set_ignored(db_session, [w.id, 99, 98], ignored=True)
    # A refused call rolls back and expires the test's objects: reload them.
    await db_session.refresh(w)
    assert exc.value.ids == (98, 99) and w.ignored_at is None


async def test_set_ignored_rejects_non_attention_status(db_session):
    w, _ = await _pair(db_session)
    p = _row("x", "parsed")
    db_session.add(p)
    await db_session.commit()
    p_id = p.id
    with pytest.raises(service.AttachmentsNotIgnorableError) as exc:
        await service.set_ignored(db_session, [w.id, p_id], ignored=True)
    await db_session.refresh(w)
    assert exc.value.ids == (p_id,) and w.ignored_at is None


async def test_restore_accepts_any_status(db_session):
    w, _ = await _pair(db_session)
    w.status = "parsed"
    w.ignored_at = NOW
    await db_session.commit()
    assert await service.set_ignored(db_session, [w.id], ignored=False) == 1
    assert w.ignored_at is None
