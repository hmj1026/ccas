"""Unit tests for ccas.parser.staging data-access helpers.

Exercises the read/write paths against a real in-memory SQLite async engine
so the SQL actually executes (cascade deletes, flush-assigned PKs, etc.).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.parser.result import ParseResult, QualityFinding, TransactionItem
from ccas.parser.staging import (
    StatementWriteOutcome,
    check_bill_exists,
    create_bill_and_transactions,
    delete_existing_bill,
    fetch_parseable_attachments,
    get_bank_config,
    update_attachment_status,
    write_parsed_statement,
)
from ccas.shared.payment_rows import TransactionKind
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    BankConfig,
    Base,
    Bill,
    MerchantCorrection,
    PaymentReminder,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _make_attachment(
    status: str,
    *,
    message_id: str = "msg-001",
    attachment_id: str = "att-001",
    staged_path: str | None = "/data/staging/CTBC/bill.pdf",
) -> StagedAttachment:
    return StagedAttachment(
        bank_code="CTBC",
        gmail_message_id=message_id,
        gmail_attachment_id=attachment_id,
        message_date=datetime(2026, 3, 10),
        original_filename="bill.pdf",
        staged_path=staged_path,
        status=status,
    )


def _make_parse_result() -> ParseResult:
    return ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=12345,
        due_date=date(2026, 4, 15),
        due_date_estimated=True,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 1),
                posting_date=date(2026, 3, 3),
                merchant="全聯福利中心",
                amount=350,
                currency="TWD",
            ),
            TransactionItem(
                trans_date=date(2026, 3, 15),
                merchant="AMAZON.COM",
                amount=403,
                currency="USD",
                original_amount=13,
                card_last4="1234",
                installment_current=2,
                installment_total=12,
            ),
        ),
    )


# -- fetch_parseable_attachments --


class TestFetchParseableAttachments:
    async def test_default_returns_decrypted_only(self, db_session):
        db_session.add(_make_attachment("decrypted", attachment_id="a1"))
        db_session.add(_make_attachment("parsed", message_id="m2", attachment_id="a2"))
        await db_session.flush()

        results = await fetch_parseable_attachments(db_session)

        assert [r.status for r in results] == ["decrypted"]

    async def test_force_widens_to_reparseable_statuses(self, db_session):
        db_session.add(_make_attachment("decrypted", attachment_id="a1"))
        db_session.add(_make_attachment("parsed", message_id="m2", attachment_id="a2"))
        db_session.add(
            _make_attachment("parse_failed", message_id="m3", attachment_id="a3")
        )
        await db_session.flush()

        results = await fetch_parseable_attachments(
            db_session, PipelineOptions(force=True)
        )

        assert {r.status for r in results} == {"decrypted", "parsed", "parse_failed"}


# -- get_bank_config --


class TestGetBankConfig:
    async def test_returns_config_when_present(self, db_session):
        db_session.add(
            BankConfig(
                bank_code="CTBC",
                bank_name="中國信託",
                gmail_filter="from:ctbc",
                active_parser_version="v1",
            )
        )
        await db_session.flush()

        config = await get_bank_config(db_session, "CTBC")

        assert config is not None
        assert config.active_parser_version == "v1"

    async def test_returns_none_when_missing(self, db_session):
        assert await get_bank_config(db_session, "UNKNOWN") is None


# -- check_bill_exists --


class TestCheckBillExists:
    async def test_true_when_bill_present(self, db_session):
        db_session.add(
            Bill(
                bank_code="CTBC",
                billing_month="2026-03",
                total_amount=100,
                due_date=date(2026, 4, 15),
            )
        )
        await db_session.flush()

        assert await check_bill_exists(db_session, "CTBC", "2026-03") is True

    async def test_false_when_absent(self, db_session):
        assert await check_bill_exists(db_session, "CTBC", "2099-01") is False


# -- delete_existing_bill --


class TestDeleteExistingBill:
    async def test_removes_bill_transactions_and_reminders(self, db_session):
        bill = Bill(
            bank_code="CTBC",
            billing_month="2026-03",
            total_amount=100,
            due_date=date(2026, 4, 15),
        )
        db_session.add(bill)
        await db_session.flush()

        db_session.add(
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 3, 1),
                merchant="全聯",
                amount=350,
            )
        )
        db_session.add(PaymentReminder(bill_id=bill.id, reminder_type="due_soon"))
        await db_session.flush()

        deleted = await delete_existing_bill(db_session, "CTBC", "2026-03")

        assert deleted is True
        assert (await db_session.scalar(select(func.count()).select_from(Bill))) == 0
        assert (
            await db_session.scalar(select(func.count()).select_from(Transaction))
        ) == 0
        assert (
            await db_session.scalar(select(func.count()).select_from(PaymentReminder))
        ) == 0

    async def test_removes_reminder_settings_and_banners(self, db_session):
        bill = Bill(
            bank_code="CTBC",
            billing_month="2026-03",
            total_amount=100,
            due_date=date(2026, 4, 15),
        )
        db_session.add(bill)
        await db_session.flush()
        db_session.add(ReminderSetting(bill_id=bill.id, days_before=[3]))
        db_session.add(
            ReminderBanner(
                bill_id=bill.id,
                kind="3day",
                expires_at=datetime(2026, 4, 13, tzinfo=UTC),
            )
        )
        await db_session.flush()

        assert await delete_existing_bill(db_session, "CTBC", "2026-03") is True

        for model in (Bill, ReminderSetting, ReminderBanner):
            assert (
                await db_session.scalar(select(func.count()).select_from(model))
            ) == 0

    async def test_returns_false_when_bill_missing(self, db_session):
        assert await delete_existing_bill(db_session, "CTBC", "2099-12") is False


# -- create_bill_and_transactions --


class TestCreateBillAndTransactions:
    async def test_persists_bill_and_all_transactions(self, db_session):
        parse_result = _make_parse_result()

        bill = await create_bill_and_transactions(
            db_session, parse_result, file_path="/tmp/CTBC/bill.pdf"
        )

        assert bill.id is not None
        assert bill.bank_code == "CTBC"
        assert bill.billing_month == "2026-03"
        assert bill.total_amount == 12345
        assert bill.due_date == date(2026, 4, 15)
        assert bill.due_date_estimated is True
        assert bill.file_path == "/tmp/CTBC/bill.pdf"
        assert bill.parse_method == "rules"
        assert bill.parse_confidence == 1.0
        assert bill.needs_review is False
        assert bill.review_reasons == []

        txns = (
            (await db_session.execute(select(Transaction).order_by(Transaction.id)))
            .scalars()
            .all()
        )
        assert len(txns) == 2
        assert all(t.bill_id == bill.id for t in txns)
        foreign = txns[1]
        assert foreign.currency == "USD"
        assert foreign.original_amount == 13
        assert foreign.card_last4 == "1234"
        assert foreign.installment_current == 2
        assert foreign.installment_total == 12

    async def test_persists_classifier_result_for_each_transaction_kind(
        self, db_session
    ):
        parse_result = ParseResult(
            bank_code="CATHAY",
            billing_month="2026-03",
            total_amount=100,
            due_date=date(2026, 4, 15),
            transactions=(
                TransactionItem(
                    trans_date=date(2026, 3, 1),
                    merchant="本行自動扣繳",
                    amount=-30,
                ),
                TransactionItem(
                    trans_date=date(2026, 3, 2),
                    merchant="帳單分期 04/12",
                    amount=50,
                ),
                TransactionItem(
                    trans_date=date(2026, 3, 3),
                    merchant="咖啡店",
                    amount=80,
                ),
            ),
        )

        bill = await create_bill_and_transactions(db_session, parse_result)
        rows = (
            await db_session.execute(
                select(Transaction)
                .where(Transaction.bill_id == bill.id)
                .order_by(Transaction.id)
            )
        ).scalars()

        assert [row.kind for row in rows] == [
            TransactionKind.PAYMENT,
            TransactionKind.INSTALLMENT_PRINCIPAL,
            TransactionKind.SPENDING,
        ]

    async def test_persists_unreadable_merchant_review_with_transaction(
        self, db_session
    ):
        reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
        result = replace(
            _make_parse_result(),
            needs_review=True,
            findings=(QualityFinding(reason, blocking=False),),
            transactions=(
                TransactionItem(
                    trans_date=date(2026, 3, 1),
                    posting_date=date(2026, 3, 3),
                    merchant="商家名稱無法辨識",
                    amount=91,
                    card_last4="0000",
                ),
            ),
        )

        bill = await create_bill_and_transactions(db_session, result)
        transactions = (
            (await db_session.execute(select(Transaction).order_by(Transaction.id)))
            .scalars()
            .all()
        )

        assert bill.needs_review is True
        assert bill.review_reasons == [reason]
        assert len(transactions) == 1
        assert transactions[0].merchant == "商家名稱無法辨識"

    async def test_file_path_optional(self, db_session):
        parse_result = _make_parse_result()

        bill = await create_bill_and_transactions(db_session, parse_result)

        assert bill.file_path is None

    async def test_bill_review_metadata_is_independent_from_attachment_status(
        self, db_session
    ):
        parse_result = replace(
            _make_parse_result(),
            parse_method="ocr",
            parse_confidence=0.83,
            needs_review=True,
            findings=(QualityFinding("OCR 信心不足", blocking=True),),
        )
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)

        bill = await create_bill_and_transactions(db_session, parse_result)
        await update_attachment_status(
            db_session, attachment, status=StagedAttachmentStatus.PARSED
        )

        assert bill.needs_review is True
        assert bill.review_reasons == ["OCR 信心不足"]
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert attachment.error_reason is None


# -- write_parsed_statement --


async def _seed_existing_bill(session: AsyncSession) -> Bill:
    bill = Bill(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=1,
        due_date=date(2026, 4, 15),
    )
    session.add(bill)
    await session.flush()
    session.add(
        Transaction(
            bill_id=bill.id, trans_date=date(2026, 3, 1), merchant="舊交易", amount=1
        )
    )
    await session.flush()
    return bill


async def _bills_and_merchants(session: AsyncSession) -> tuple[int, list[str]]:
    bills = await session.scalar(select(func.count()).select_from(Bill))
    merchants = (
        (await session.execute(select(Transaction.merchant).order_by(Transaction.id)))
        .scalars()
        .all()
    )
    return int(bills or 0), list(merchants)


class TestWriteParsedStatement:
    async def test_creates_bill_and_marks_attachment_parsed(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session,
            attachment,
            _make_parse_result(),
            file_path="/tmp/CTBC/bill.pdf",
            force=False,
        )

        assert outcome is StatementWriteOutcome.CREATED
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.file_path == "/tmp/CTBC/bill.pdf"
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert attachment.error_reason is None

    async def test_first_write_persists_summary_metadata(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()
        parse_result = replace(
            _make_parse_result(),
            min_payment=1200,
            closing_date=date(2026, 3, 25),
        )

        outcome = await write_parsed_statement(
            db_session,
            attachment,
            parse_result,
            file_path="/tmp/CTBC/bill.pdf",
            force=False,
        )

        assert outcome is StatementWriteOutcome.CREATED
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.min_payment == 1200
        assert bill.closing_date == date(2026, 3, 25)

    async def test_existing_bill_is_skipped_without_force(self, db_session):
        await _seed_existing_bill(db_session)
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session, attachment, _make_parse_result(), file_path=None, force=False
        )

        assert outcome is StatementWriteOutcome.SKIPPED
        assert await _bills_and_merchants(db_session) == (1, ["舊交易"])
        assert attachment.status == StagedAttachmentStatus.PARSED

    @pytest.mark.parametrize(
        "parse_result",
        [
            _make_parse_result(),
            replace(
                _make_parse_result(),
                total_amount=1,
                due_date=date(2026, 4, 16),
            ),
        ],
        ids=["different-total", "different-due-date"],
    )
    async def test_collision_with_different_statement_logs_bill_mismatch(
        self, db_session, caplog, parse_result
    ):
        existing_bill = await _seed_existing_bill(db_session)
        existing_bill.file_path = "/data/staging/CTBC/msg-001_bill.pdf"
        attachment = _make_attachment(
            "decrypted",
            message_id="msg-002",
            attachment_id="att-002",
            staged_path="/data/staging/CTBC/msg-002_bill.pdf",
        )
        db_session.add(attachment)
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            await write_parsed_statement(
                db_session,
                attachment,
                parse_result,
                file_path="/data/staging/CTBC/msg-002_bill.pdf",
                force=False,
            )

        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        assert any(
            "CTBC" in message
            and "2026-03" in message
            and "existing_total=1" in message
            and f"new_total={parse_result.total_amount}" in message
            for message in warnings
        )

    async def test_collision_with_matching_statement_data_does_not_log_warning(
        self, db_session, caplog
    ):
        existing_bill = await _seed_existing_bill(db_session)
        existing_bill.file_path = "/data/staging/CTBC/msg-001_bill.pdf"
        attachment = _make_attachment(
            "decrypted",
            message_id="msg-002",
            attachment_id="att-002",
            staged_path="/data/staging/CTBC/msg-002_bill.pdf",
        )
        db_session.add(attachment)
        await db_session.flush()
        parse_result = replace(_make_parse_result(), total_amount=1)

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            await write_parsed_statement(
                db_session,
                attachment,
                parse_result,
                file_path="/data/staging/CTBC/msg-002_bill.pdf",
                force=False,
            )

        assert not [
            record for record in caplog.records if record.levelno == logging.WARNING
        ]

    async def test_force_reparse_of_same_statement_does_not_log_mismatch(
        self, db_session, caplog
    ):
        file_path = "/data/staging/CTBC/msg-001_bill.pdf"
        existing_bill = await _seed_existing_bill(db_session)
        existing_bill.file_path = file_path
        attachment = _make_attachment("parsed", staged_path=file_path)
        db_session.add(attachment)
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            await write_parsed_statement(
                db_session,
                attachment,
                _make_parse_result(),
                file_path=file_path,
                force=True,
            )

        assert not any(
            "CTBC" in record.getMessage() and "2026-03" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        )

    async def test_force_rebuilds_existing_bill(self, db_session):
        await _seed_existing_bill(db_session)
        attachment = _make_attachment("parsed")
        db_session.add(attachment)
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session, attachment, _make_parse_result(), file_path=None, force=True
        )

        assert outcome is StatementWriteOutcome.REBUILT
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.total_amount == 12345
        assert attachment.status == StagedAttachmentStatus.PARSED

    async def test_force_reparse_persists_metadata_for_existing_bill(self, db_session):
        await _seed_existing_bill(db_session)
        attachment = _make_attachment("parsed")
        db_session.add(attachment)
        await db_session.flush()
        parse_result = replace(
            _make_parse_result(),
            min_payment=1200,
            closing_date=date(2026, 3, 25),
        )

        outcome = await write_parsed_statement(
            db_session, attachment, parse_result, file_path=None, force=True
        )

        assert outcome is StatementWriteOutcome.REBUILT
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.min_payment == 1200
        assert bill.closing_date == date(2026, 3, 25)

    async def test_force_preserves_custom_reminder_setting(self, db_session):
        old_bill = await _seed_existing_bill(db_session)
        old_bill_id = old_bill.id
        # 另一張較晚建立的帳單佔住下一個 id，確保重建後的帳單不會沿用舊 id。
        db_session.add(
            Bill(
                bank_code="CTBC",
                billing_month="2026-04",
                total_amount=1,
                due_date=date(2026, 5, 15),
            )
        )
        db_session.add(
            ReminderSetting(
                bill_id=old_bill_id,
                enabled=False,
                days_before=[7, 2],
                channel=ReminderChannel.BOTH,
            )
        )
        attachment = _make_attachment("parsed")
        db_session.add(attachment)
        await db_session.flush()

        await write_parsed_statement(
            db_session, attachment, _make_parse_result(), file_path=None, force=True
        )

        new_bill = (
            await db_session.execute(
                select(Bill).where(Bill.billing_month == "2026-03")
            )
        ).scalar_one()
        settings = (await db_session.execute(select(ReminderSetting))).scalars().all()
        assert new_bill.id != old_bill_id
        assert len(settings) == 1
        assert settings[0].bill_id == new_bill.id
        assert settings[0].enabled is False
        assert settings[0].days_before == [7, 2]
        assert settings[0].channel == ReminderChannel.BOTH

    async def test_force_without_reminder_setting_creates_none(self, db_session):
        await _seed_existing_bill(db_session)
        attachment = _make_attachment("parsed")
        db_session.add(attachment)
        await db_session.flush()

        await write_parsed_statement(
            db_session, attachment, _make_parse_result(), file_path=None, force=True
        )

        count = await db_session.scalar(
            select(func.count()).select_from(ReminderSetting)
        )
        assert count == 0

    async def test_force_without_existing_bill_creates(self, db_session):
        attachment = _make_attachment("parse_failed")
        db_session.add(attachment)
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session, attachment, _make_parse_result(), file_path=None, force=True
        )

        assert outcome is StatementWriteOutcome.CREATED


# -- update_attachment_status --


class TestUpdateAttachmentStatus:
    async def test_sets_status_and_error_reason(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()

        await update_attachment_status(
            db_session,
            attachment,
            status=StagedAttachmentStatus.PARSE_FAILED,
            error_reason="boom",
        )

        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
        assert attachment.error_reason == "boom"

    async def test_clears_error_reason_on_success(self, db_session):
        attachment = _make_attachment("decrypted")
        attachment.error_reason = "previous failure"
        db_session.add(attachment)
        await db_session.flush()

        await update_attachment_status(
            db_session,
            attachment,
            status=StagedAttachmentStatus.PARSED,
        )

        assert attachment.status == StagedAttachmentStatus.PARSED
        assert attachment.error_reason is None


def _no_payment_due_result() -> ParseResult:
    return replace(
        _make_parse_result(),
        total_amount=0,
        due_date=None,
        due_date_estimated=False,
        no_payment_due=True,
    )


class TestBillWithoutDueDate:
    async def test_is_created_paid_with_its_transactions(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session,
            attachment,
            _no_payment_due_result(),
            file_path=None,
            force=False,
        )

        assert outcome is StatementWriteOutcome.CREATED
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.due_date is None
        assert bill.is_paid is True
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )

    async def test_forced_reparse_leaves_it_settled(self, db_session):
        first = _make_attachment("decrypted")
        db_session.add(first)
        await db_session.flush()
        await write_parsed_statement(
            db_session, first, _no_payment_due_result(), file_path="a.pdf", force=False
        )

        outcome = await write_parsed_statement(
            db_session, first, _no_payment_due_result(), file_path="a.pdf", force=True
        )

        assert outcome is StatementWriteOutcome.REBUILT
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.due_date is None
        assert bill.is_paid is True

    async def test_bill_with_due_date_is_still_created_unpaid(self, db_session):
        bill = await create_bill_and_transactions(db_session, _make_parse_result())

        assert bill.is_paid is False


# -- merchant corrections (ADR-0006) --


def _one_merchant_result(
    merchant: str, *, bank_code: str = "CTBC", amount: int = 120
) -> ParseResult:
    return replace(
        _make_parse_result(),
        bank_code=bank_code,
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 4), merchant=merchant, amount=amount
            ),
        ),
    )


async def _stored_rows(session: AsyncSession) -> list[tuple[str, str | None, str]]:
    rows = (
        await session.execute(
            select(
                Transaction.merchant, Transaction.parsed_merchant, Transaction.kind
            ).order_by(Transaction.id)
        )
    ).all()
    return [(row[0], row[1], row[2]) for row in rows]


class TestMerchantCorrectionsAtParseTime:
    async def test_matching_correction_rewrites_merchant_and_keeps_parsed_text(
        self, db_session
    ):
        db_session.add(
            MerchantCorrection(
                bank_code="CTBC", parsed_text="測試殘字店", corrected_text="測試商店"
            )
        )
        await db_session.flush()

        await create_bill_and_transactions(
            db_session, _one_merchant_result("測試殘字店")
        )

        assert await _stored_rows(db_session) == [
            ("測試商店", "測試殘字店", TransactionKind.SPENDING)
        ]

    async def test_text_without_correction_is_stored_as_parsed(self, db_session):
        await create_bill_and_transactions(db_session, _one_merchant_result("另一家店"))

        assert await _stored_rows(db_session) == [
            ("另一家店", None, TransactionKind.SPENDING)
        ]

    async def test_another_banks_correction_is_not_applied(self, db_session):
        db_session.add(
            MerchantCorrection(
                bank_code="ESUN", parsed_text="測試殘字店", corrected_text="測試商店"
            )
        )
        await db_session.flush()

        await create_bill_and_transactions(
            db_session, _one_merchant_result("測試殘字店")
        )

        assert await _stored_rows(db_session) == [
            ("測試殘字店", None, TransactionKind.SPENDING)
        ]

    async def test_unreadable_placeholder_is_never_corrected(self, db_session):
        # The API refuses such a correction; a row written some other way must
        # still not turn the placeholder into a real merchant.
        db_session.add(
            MerchantCorrection(
                bank_code="CTBC",
                parsed_text="商家名稱無法辨識",
                corrected_text="測試商店",
            )
        )
        await db_session.flush()

        await create_bill_and_transactions(
            db_session, _one_merchant_result("商家名稱無法辨識")
        )

        assert await _stored_rows(db_session) == [
            ("商家名稱無法辨識", None, TransactionKind.SPENDING)
        ]

    async def test_kind_follows_the_corrected_text(self, db_session):
        db_session.add(
            MerchantCorrection(
                bank_code="CATHAY",
                parsed_text="本行自勤扣繳",
                corrected_text="本行自動扣繳",
            )
        )
        await db_session.flush()

        await create_bill_and_transactions(
            db_session,
            _one_merchant_result("本行自勤扣繳", bank_code="CATHAY", amount=-30),
        )

        assert await _stored_rows(db_session) == [
            ("本行自動扣繳", "本行自勤扣繳", TransactionKind.PAYMENT)
        ]

    async def test_forced_reparse_applies_a_correction_stored_since(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()
        result = _one_merchant_result("測試殘字店")
        await write_parsed_statement(
            db_session, attachment, result, file_path="a.pdf", force=False
        )
        assert await _stored_rows(db_session) == [
            ("測試殘字店", None, TransactionKind.SPENDING)
        ]
        db_session.add(
            MerchantCorrection(
                bank_code="CTBC", parsed_text="測試殘字店", corrected_text="測試商店"
            )
        )
        await db_session.flush()

        outcome = await write_parsed_statement(
            db_session, attachment, result, file_path="a.pdf", force=True
        )

        assert outcome is StatementWriteOutcome.REBUILT
        assert await _stored_rows(db_session) == [
            ("測試商店", "測試殘字店", TransactionKind.SPENDING)
        ]


# -- manual edits survive a forced re-parse (#278) --


def _result_with(*items: TransactionItem) -> ParseResult:
    return replace(_make_parse_result(), transactions=items)


def _item(merchant: str, amount: int, day: int = 4) -> TransactionItem:
    return TransactionItem(
        trans_date=date(2026, 3, day), merchant=merchant, amount=amount
    )


async def _write(
    session: AsyncSession, result: ParseResult, *, force: bool
) -> StatementWriteOutcome:
    attachment = (await session.execute(select(StagedAttachment))).scalar_one_or_none()
    if attachment is None:
        attachment = _make_attachment("decrypted")
        session.add(attachment)
        await session.flush()
    return await write_parsed_statement(
        session, attachment, result, file_path="a.pdf", force=force
    )


async def _transactions(session: AsyncSession) -> list[Transaction]:
    rows = await session.execute(select(Transaction).order_by(Transaction.id))
    return list(rows.scalars().all())


class TestManualEditsSurviveForcedReparse:
    async def test_every_manual_edit_is_carried_to_the_rebuilt_transaction(
        self, db_session
    ):
        result = _result_with(_item("甲店", 100), _item("乙店", 200))
        await _write(db_session, result, force=False)
        edited = (await _transactions(db_session))[1]
        edited.category = "餐飲"
        edited.manual_category_override = True
        edited.note = "聚餐"
        edited.tags = ["報帳", "三月"]
        edited.merchant_alias = "乙"
        await db_session.flush()

        await _write(db_session, result, force=True)

        untouched, rebuilt = await _transactions(db_session)
        assert (rebuilt.merchant, rebuilt.category) == ("乙店", "餐飲")
        assert rebuilt.manual_category_override is True
        assert rebuilt.note == "聚餐"
        assert rebuilt.tags == ["報帳", "三月"]
        assert rebuilt.merchant_alias == "乙"
        assert untouched.category is None
        assert untouched.manual_category_override is False
        assert (untouched.note, untouched.tags, untouched.merchant_alias) == (
            None,
            [],
            "",
        )

    async def test_an_automatic_category_is_not_carried(self, db_session):
        result = _result_with(_item("甲店", 100))
        await _write(db_session, result, force=False)
        (row,) = await _transactions(db_session)
        row.category = "餐飲"
        row.note = "備註"
        await db_session.flush()

        await _write(db_session, result, force=True)

        (rebuilt,) = await _transactions(db_session)
        assert rebuilt.note == "備註"
        assert rebuilt.category is None
        assert rebuilt.manual_category_override is False

    async def test_edit_follows_its_transaction_when_the_merchant_reading_changes(
        self, db_session
    ):
        await _write(db_session, _result_with(_item("殘字店", 100)), force=False)
        (row,) = await _transactions(db_session)
        row.note = "備註"
        await db_session.flush()

        await _write(db_session, _result_with(_item("正確商店", 100)), force=True)

        (rebuilt,) = await _transactions(db_session)
        assert (rebuilt.merchant, rebuilt.note) == ("正確商店", "備註")

    async def test_same_day_same_amount_rows_keep_their_own_edits(self, db_session):
        result = _result_with(_item("捷運", 35), _item("公車", 35), _item("捷運", 35))
        await _write(db_session, result, force=False)
        rows = await _transactions(db_session)
        rows[1].note = "公車那筆"
        rows[2].note = "第二趟捷運"
        await db_session.flush()

        await _write(db_session, result, force=True)

        assert [(t.merchant, t.note) for t in await _transactions(db_session)] == [
            ("捷運", None),
            ("公車", "公車那筆"),
            ("捷運", "第二趟捷運"),
        ]

    async def test_merchant_text_decides_when_the_row_count_changes(self, db_session):
        await _write(
            db_session, _result_with(_item("捷運", 35), _item("公車", 35)), force=False
        )
        rows = await _transactions(db_session)
        rows[1].note = "公車那筆"
        await db_session.flush()

        await _write(
            db_session,
            _result_with(_item("新增列", 35), _item("捷運", 35), _item("公車", 35)),
            force=True,
        )

        assert [(t.merchant, t.note) for t in await _transactions(db_session)] == [
            ("新增列", None),
            ("捷運", None),
            ("公車", "公車那筆"),
        ]

    async def test_edit_with_no_matching_row_is_dropped_and_reported(
        self, db_session, caplog
    ):
        await _write(
            db_session,
            _result_with(_item("甲店", 100), _item("乙店", 200)),
            force=False,
        )
        rows = await _transactions(db_session)
        rows[0].note = "留得住"
        rows[1].note = "對不上"
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            outcome = await _write(
                db_session,
                _result_with(_item("甲店", 100), _item("乙店", 999)),
                force=True,
            )

        assert outcome is StatementWriteOutcome.REBUILT
        assert [t.note for t in await _transactions(db_session)] == ["留得住", None]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].args == ("CTBC", "2026-03", 1, 2)

    async def test_ambiguous_rows_are_not_guessed(self, db_session, caplog):
        await _write(
            db_session,
            _result_with(_item("殘字一", 35), _item("殘字二", 35)),
            force=False,
        )
        rows = await _transactions(db_session)
        rows[1].note = "第二筆"
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            await _write(
                db_session,
                _result_with(_item("新一", 35), _item("新二", 35), _item("新三", 35)),
                force=True,
            )

        assert [t.note for t in await _transactions(db_session)] == [None, None, None]
        assert [r.args for r in caplog.records if r.levelno == logging.WARNING] == [
            ("CTBC", "2026-03", 1, 1)
        ]

    async def test_edit_follows_a_row_whose_year_was_corrected(
        self, db_session, caplog
    ):
        """#286: a parser fix moves the row to another year, same MM/DD."""
        wrong_year = replace(_item("甲店", 100), trans_date=date(2025, 3, 4))
        await _write(
            db_session, _result_with(wrong_year, _item("乙店", 100, 5)), force=False
        )
        rows = await _transactions(db_session)
        rows[0].note = "年份修正"
        rows[1].note = "日期沒變"
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            await _write(
                db_session,
                _result_with(_item("甲店", 100), _item("乙店", 100, 5)),
                force=True,
            )

        assert [t.note for t in await _transactions(db_session)] == [
            "年份修正",
            "日期沒變",
        ]
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    async def test_exact_date_wins_over_the_same_day_of_another_year(self, db_session):
        last_year = replace(_item("分期", 100), trans_date=date(2025, 3, 4))
        await _write(
            db_session, _result_with(last_year, _item("分期", 100)), force=False
        )
        rows = await _transactions(db_session)
        rows[0].note = "去年"
        rows[1].note = "今年"
        await db_session.flush()

        await _write(
            db_session, _result_with(_item("分期", 100), last_year), force=True
        )

        assert [
            (t.trans_date.year, t.note) for t in await _transactions(db_session)
        ] == [(2026, "今年"), (2025, "去年")]

    async def test_edit_survives_a_merchant_correction(self, db_session):
        result = _result_with(_item("殘字店", 100))
        await _write(db_session, result, force=False)
        (row,) = await _transactions(db_session)
        row.note = "備註"
        db_session.add(
            MerchantCorrection(
                bank_code="CTBC", parsed_text="殘字店", corrected_text="測試商店"
            )
        )
        await db_session.flush()

        await _write(db_session, result, force=True)

        (rebuilt,) = await _transactions(db_session)
        assert (rebuilt.merchant, rebuilt.note) == ("測試商店", "備註")

    async def test_a_bill_marked_paid_stays_paid(self, db_session):
        result = _result_with(_item("甲店", 100))
        await _write(db_session, result, force=False)
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.is_paid is False
        bill.is_paid = True
        await db_session.flush()

        await _write(db_session, result, force=True)

        rebuilt = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt.is_paid is True

    async def test_paid_is_not_carried_to_a_statement_with_another_total(
        self, db_session
    ):
        result = _result_with(_item("甲店", 100))
        await _write(db_session, result, force=False)
        bill = (await db_session.execute(select(Bill))).scalar_one()
        bill.is_paid = True
        await db_session.flush()

        await _write(db_session, replace(result, total_amount=99999), force=True)

        rebuilt = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt.is_paid is False


# -- delivery state survives a forced re-parse (#283) --


async def _sent_reminders(session: AsyncSession) -> list[tuple[int, str]]:
    rows = await session.execute(
        select(PaymentReminder.bill_id, PaymentReminder.reminder_type).order_by(
            PaymentReminder.reminder_type
        )
    )
    return [(bill_id, kind) for bill_id, kind in rows.all()]


async def _notify_and_send_reminders(session: AsyncSession) -> Bill:
    """Mark the bill notified with confirmed 3day/new_bill and an in-flight 1day."""
    bill = (await session.execute(select(Bill))).scalar_one()
    bill.is_notified = True
    session.add_all(
        [
            PaymentReminder(bill_id=bill.id, reminder_type="new_bill"),
            PaymentReminder(bill_id=bill.id, reminder_type="3day"),
            PaymentReminder(
                bill_id=bill.id,
                reminder_type="1day",
                delivery_claimed_at=datetime.now(UTC),
            ),
        ]
    )
    await session.flush()
    return bill


class TestDeliveryStateSurvivesForcedReparse:
    async def test_notified_flag_and_sent_reminders_move_to_the_rebuilt_bill(
        self, db_session
    ):
        result = _result_with(_item("甲店", 100))
        await _write(db_session, result, force=False)
        await _notify_and_send_reminders(db_session)

        await _write(db_session, result, force=True)

        rebuilt = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt.is_notified is True
        assert await _sent_reminders(db_session) == [
            (rebuilt.id, "3day"),
            (rebuilt.id, "new_bill"),
        ]

    async def test_a_statement_with_another_due_date_is_notified_again(
        self, db_session
    ):
        result = _result_with(_item("甲店", 100))
        await _write(db_session, result, force=False)
        await _notify_and_send_reminders(db_session)

        await _write(
            db_session, replace(result, due_date=date(2026, 4, 30)), force=True
        )

        rebuilt = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt.is_notified is False
        assert await _sent_reminders(db_session) == []
