"""Unit tests for ccas.parser.staging data-access helpers.

Exercises the read/write paths against a real in-memory SQLite async engine
so the SQL actually executes (cascade deletes, flush-assigned PKs, etc.).
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.parser.result import (
    ForeignCurrencyBalance,
    ParseResult,
    QualityFinding,
    TransactionItem,
)
from ccas.parser.staging import (
    StatementWriteOutcome,
    fetch_parseable_attachments,
    get_bank_config,
    update_attachment_status,
)
from ccas.parser.staging import write_parsed_statement as _write_parsed_statement
from ccas.shared.payment_rows import TransactionKind
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    BankConfig,
    Base,
    Bill,
    BillForeignBalance,
    MerchantCorrection,
    PaymentReminder,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
)
from ccas.storage.write_transaction import write_transaction


async def write_parsed_statement(
    session: AsyncSession,
    attachment: StagedAttachment,
    result: ParseResult,
    *,
    file_path: str | None,
    force: bool,
) -> StatementWriteOutcome:
    """Call it as the parse stage does: committed rows, reloaded under the lock."""
    await session.commit()
    async with write_transaction(session):
        await session.refresh(attachment)
        return await _write_parsed_statement(
            session, attachment, result, file_path=file_path, force=force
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


async def _reset_db(session: AsyncSession) -> None:
    """Clear all rows between sub-cases inside a consolidated test."""
    for table in reversed(Base.metadata.sorted_tables):
        await session.execute(table.delete())
    await session.flush()
    session.expunge_all()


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
    async def test_default_returns_decrypted_and_force_widens_statuses(
        self, db_session
    ):
        db_session.add(_make_attachment("decrypted", attachment_id="a1"))
        db_session.add(_make_attachment("parsed", message_id="m2", attachment_id="a2"))
        db_session.add(
            _make_attachment("parse_failed", message_id="m3", attachment_id="a3")
        )
        await db_session.flush()

        default_results = await fetch_parseable_attachments(db_session)
        assert [r.status for r in default_results] == ["decrypted"]

        forced_results = await fetch_parseable_attachments(
            db_session, PipelineOptions(force=True)
        )
        assert {r.status for r in forced_results} == {
            "decrypted",
            "parsed",
            "parse_failed",
        }


# -- get_bank_config --


class TestGetBankConfig:
    async def test_returns_config_when_present_and_none_when_missing(self, db_session):
        assert await get_bank_config(db_session, "UNKNOWN") is None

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


async def _write(
    session: AsyncSession,
    result: ParseResult,
    *,
    force: bool = False,
    file_path: str | None = "a.pdf",
) -> StatementWriteOutcome:
    attachment = (await session.execute(select(StagedAttachment))).scalar_one_or_none()
    if attachment is None:
        attachment = _make_attachment("decrypted")
        attachment.bank_code = result.bank_code
        session.add(attachment)
        await session.flush()
    return await write_parsed_statement(
        session, attachment, result, file_path=file_path, force=force
    )


class TestStatementCreation:
    async def test_persists_bill_transactions_and_optional_file_path(self, db_session):
        parse_result = _make_parse_result()

        await _write(db_session, parse_result, file_path="/tmp/CTBC/bill.pdf")
        bill = (await db_session.scalars(select(Bill))).one()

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

        await _reset_db(db_session)
        await _write(db_session, parse_result, file_path=None)
        no_path_bill = (await db_session.scalars(select(Bill))).one()
        assert no_path_bill.file_path is None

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

        await _write(db_session, parse_result, file_path=None)
        bill = (await db_session.scalars(select(Bill))).one()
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

    async def test_persists_review_metadata_independently_from_attachment_status(
        self, db_session
    ):
        # Non-blocking unreadable merchant review still persists the transaction.
        reason = "CTBC 有 1 筆交易的商家名稱無法辨識"
        unreadable_result = replace(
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
        await _write(db_session, unreadable_result, file_path=None)
        bill = (await db_session.scalars(select(Bill))).one()
        transactions = (
            (await db_session.execute(select(Transaction).order_by(Transaction.id)))
            .scalars()
            .all()
        )
        assert bill.needs_review is True
        assert bill.review_reasons == [reason]
        assert len(transactions) == 1
        assert transactions[0].merchant == "商家名稱無法辨識"

        # Blocking OCR review metadata does not mark the attachment failed.
        await _reset_db(db_session)
        ocr_result = replace(
            _make_parse_result(),
            parse_method="ocr",
            parse_confidence=0.83,
            needs_review=True,
            findings=(QualityFinding("OCR 信心不足", blocking=True),),
        )
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)

        await write_parsed_statement(
            db_session, attachment, ocr_result, file_path=None, force=False
        )
        ocr_bill = (await db_session.scalars(select(Bill))).one()
        assert ocr_bill.needs_review is True
        assert ocr_bill.review_reasons == ["OCR 信心不足"]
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
    async def test_force_replaces_foreign_balances(self, db_session):
        result = replace(
            _make_parse_result(),
            foreign_balances=(ForeignCurrencyBalance("JPY", Decimal("6000")),),
        )
        await _write(db_session, result)
        assert await db_session.scalar(select(BillForeignBalance.currency)) == "JPY"
        updated = replace(
            result,
            foreign_balances=(
                ForeignCurrencyBalance("USD", Decimal("12.34"), Decimal("5.01")),
            ),
        )
        assert (
            await _write(db_session, updated, force=True)
            is StatementWriteOutcome.REBUILT
        )
        bill = (await db_session.scalars(select(Bill))).one()
        balance = (await db_session.scalars(select(BillForeignBalance))).one()
        assert balance.bill_id == bill.id
        assert balance.currency == "USD"
        assert balance.total_amount == Decimal("12.34")
        assert balance.min_payment == Decimal("5.01")

    async def test_creates_bill_with_metadata_for_normal_and_force_without_existing(
        self, db_session
    ):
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
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.file_path == "/tmp/CTBC/bill.pdf"
        assert bill.min_payment == 1200
        assert bill.closing_date == date(2026, 3, 25)
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert attachment.error_reason is None

        # force=True when no existing bill exists creates normally.
        await _reset_db(db_session)
        failed_attachment = _make_attachment("parse_failed")
        db_session.add(failed_attachment)
        await db_session.flush()

        forced_outcome = await write_parsed_statement(
            db_session,
            failed_attachment,
            _make_parse_result(),
            file_path=None,
            force=True,
        )
        assert forced_outcome is StatementWriteOutcome.CREATED

    async def test_existing_bill_skipped_without_force_and_logs_only_on_mismatch(
        self, db_session, caplog
    ):
        # Basic skip without force keeps old bill and marks attachment parsed.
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

        # Collision logging: mismatched total/due-date warn; matching stays silent.
        collision_cases = [
            ("different-total", _make_parse_result(), True),
            (
                "different-due-date",
                replace(
                    _make_parse_result(),
                    total_amount=1,
                    due_date=date(2026, 4, 16),
                ),
                True,
            ),
            ("matching-data", replace(_make_parse_result(), total_amount=1), False),
        ]
        for label, parse_result, expect_warning in collision_cases:
            await _reset_db(db_session)
            caplog.clear()
            existing_bill = await _seed_existing_bill(db_session)
            existing_bill.file_path = "/data/staging/CTBC/msg-001_bill.pdf"
            other = _make_attachment(
                "decrypted",
                message_id="msg-002",
                attachment_id="att-002",
                staged_path="/data/staging/CTBC/msg-002_bill.pdf",
            )
            db_session.add(other)
            await db_session.flush()

            with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
                await write_parsed_statement(
                    db_session,
                    other,
                    parse_result,
                    file_path="/data/staging/CTBC/msg-002_bill.pdf",
                    force=False,
                )

            warnings = [
                record.getMessage()
                for record in caplog.records
                if record.levelno == logging.WARNING
            ]
            if expect_warning:
                assert any(
                    "CTBC" in message
                    and "2026-03" in message
                    and "existing_total=1" in message
                    and f"new_total={parse_result.total_amount}" in message
                    for message in warnings
                ), f"case {label!r}: expected mismatch warning"
            else:
                assert not warnings, f"case {label!r}: unexpected warnings {warnings}"

    async def test_force_rebuilds_existing_bill_clears_reminders_and_updates_metadata(
        self, db_session, caplog
    ):
        file_path = "/data/staging/CTBC/msg-001_bill.pdf"
        old = await _seed_existing_bill(db_session)
        old.file_path = file_path
        db_session.add(PaymentReminder(bill_id=old.id, reminder_type="due_soon"))
        db_session.add(
            ReminderBanner(
                bill_id=old.id,
                kind="3day",
                expires_at=datetime(2026, 4, 13, tzinfo=UTC),
            )
        )
        attachment = _make_attachment("parsed", staged_path=file_path)
        db_session.add(attachment)
        await db_session.flush()
        parse_result = replace(
            _make_parse_result(),
            min_payment=1200,
            closing_date=date(2026, 3, 25),
        )

        with caplog.at_level(logging.WARNING, logger="ccas.parser.staging"):
            outcome = await write_parsed_statement(
                db_session,
                attachment,
                parse_result,
                file_path=file_path,
                force=True,
            )

        assert outcome is StatementWriteOutcome.REBUILT
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.total_amount == 12345
        assert bill.min_payment == 1200
        assert bill.closing_date == date(2026, 3, 25)
        assert await db_session.scalar(select(ReminderBanner)) is None
        assert await db_session.scalar(select(PaymentReminder)) is None
        assert attachment.status == StagedAttachmentStatus.PARSED
        assert not any(
            "CTBC" in record.getMessage() and "2026-03" in record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        )

    async def test_force_preserves_or_omits_custom_reminder_setting(self, db_session):
        old_bill = await _seed_existing_bill(db_session)
        old_bill_id = old_bill.id
        # 另一張較晚建立的帳單佔住下一個 id；重建後的帳單仍沿用舊 id。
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
        assert new_bill.id == old_bill_id
        assert len(settings) == 1
        assert settings[0].bill_id == new_bill.id
        assert settings[0].enabled is False
        assert settings[0].days_before == [7, 2]
        assert settings[0].channel == ReminderChannel.BOTH

        # Without an existing ReminderSetting, forced rebuild creates none.
        await _reset_db(db_session)
        await _seed_existing_bill(db_session)
        plain_attachment = _make_attachment("parsed")
        db_session.add(plain_attachment)
        await db_session.flush()

        await write_parsed_statement(
            db_session,
            plain_attachment,
            _make_parse_result(),
            file_path=None,
            force=True,
        )
        count = await db_session.scalar(
            select(func.count()).select_from(ReminderSetting)
        )
        assert count == 0


# -- update_attachment_status --


class TestUpdateAttachmentStatus:
    async def test_sets_and_clears_status_and_error_reason(self, db_session):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.commit()

        async with write_transaction(db_session):
            await db_session.refresh(attachment)
            await update_attachment_status(
                db_session,
                attachment,
                status=StagedAttachmentStatus.PARSE_FAILED,
                error_reason="boom",
            )
        assert attachment.status == StagedAttachmentStatus.PARSE_FAILED
        assert attachment.error_reason == "boom"

        async with write_transaction(db_session):
            await db_session.refresh(attachment)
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
    async def test_no_payment_due_bill_stays_paid_while_due_date_bill_stays_unpaid(
        self, db_session
    ):
        attachment = _make_attachment("decrypted")
        db_session.add(attachment)
        await db_session.flush()

        created = await write_parsed_statement(
            db_session,
            attachment,
            _no_payment_due_result(),
            file_path="a.pdf",
            force=False,
        )
        assert created is StatementWriteOutcome.CREATED
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.due_date is None
        assert bill.is_paid is True
        assert await _bills_and_merchants(db_session) == (
            1,
            ["全聯福利中心", "AMAZON.COM"],
        )

        rebuilt = await write_parsed_statement(
            db_session,
            attachment,
            _no_payment_due_result(),
            file_path="a.pdf",
            force=True,
        )
        assert rebuilt is StatementWriteOutcome.REBUILT
        rebuilt_bill = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt_bill.due_date is None
        assert rebuilt_bill.is_paid is True

        await _reset_db(db_session)
        await _write(db_session, _make_parse_result(), file_path=None)
        unpaid_bill = (await db_session.scalars(select(Bill))).one()
        assert unpaid_bill.is_paid is False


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
    async def test_correction_matching_scoping_placeholder_and_kind_rules(
        self, db_session
    ):
        cases: list[
            tuple[
                str,
                MerchantCorrection | None,
                ParseResult,
                list[tuple[str, str | None, str]],
            ]
        ] = [
            (
                "matching-correction",
                MerchantCorrection(
                    bank_code="CTBC",
                    parsed_text="測試殘字店",
                    corrected_text="測試商店",
                ),
                _one_merchant_result("測試殘字店"),
                [("測試商店", "測試殘字店", TransactionKind.SPENDING)],
            ),
            (
                "no-correction",
                None,
                _one_merchant_result("另一家店"),
                [("另一家店", None, TransactionKind.SPENDING)],
            ),
            (
                "other-bank-ignored",
                MerchantCorrection(
                    bank_code="ESUN",
                    parsed_text="測試殘字店",
                    corrected_text="測試商店",
                ),
                _one_merchant_result("測試殘字店"),
                [("測試殘字店", None, TransactionKind.SPENDING)],
            ),
            (
                "unreadable-placeholder-never-corrected",
                MerchantCorrection(
                    bank_code="CTBC",
                    parsed_text="商家名稱無法辨識",
                    corrected_text="測試商店",
                ),
                _one_merchant_result("商家名稱無法辨識"),
                [("商家名稱無法辨識", None, TransactionKind.SPENDING)],
            ),
            (
                "kind-follows-corrected-text",
                MerchantCorrection(
                    bank_code="CATHAY",
                    parsed_text="本行自勤扣繳",
                    corrected_text="本行自動扣繳",
                ),
                _one_merchant_result("本行自勤扣繳", bank_code="CATHAY", amount=-30),
                [("本行自動扣繳", "本行自勤扣繳", TransactionKind.PAYMENT)],
            ),
        ]
        for label, correction, result, expected in cases:
            await _reset_db(db_session)
            if correction is not None:
                db_session.add(correction)
                await db_session.flush()
            await _write(db_session, result)
            assert await _stored_rows(db_session) == expected, f"case {label!r}"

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


async def _transactions(session: AsyncSession) -> list[Transaction]:
    rows = await session.execute(select(Transaction).order_by(Transaction.id))
    return list(rows.scalars().all())


class TestManualEditsSurviveForcedReparse:
    async def test_manual_edits_and_paid_flag_survive_while_auto_category_does_not(
        self, db_session
    ):
        result = _result_with(_item("甲店", 100), _item("乙店", 200))
        await _write(db_session, result, force=False)
        bill = (await db_session.execute(select(Bill))).scalar_one()
        assert bill.is_paid is False
        bill.is_paid = True
        first, edited = await _transactions(db_session)
        # Automatic category on row 0 should not carry; manual edits on row 1 should.
        first.category = "餐飲"
        first.note = "自動分類不保留"
        edited.category = "餐飲"
        edited.manual_category_override = True
        edited.note = "聚餐"
        edited.tags = ["報帳", "三月"]
        edited.merchant_alias = "乙"
        await db_session.flush()

        await _write(db_session, result, force=True)

        rebuilt_bill = (await db_session.execute(select(Bill))).scalar_one()
        assert rebuilt_bill.is_paid is True
        untouched, rebuilt = await _transactions(db_session)
        assert (rebuilt.merchant, rebuilt.category) == ("乙店", "餐飲")
        assert rebuilt.manual_category_override is True
        assert rebuilt.note == "聚餐"
        assert rebuilt.tags == ["報帳", "三月"]
        assert rebuilt.merchant_alias == "乙"
        assert untouched.note == "自動分類不保留"
        assert untouched.category is None
        assert untouched.manual_category_override is False
        assert (untouched.tags, untouched.merchant_alias) == ([], "")

    async def test_edit_follows_reading_change_and_merchant_correction(
        self, db_session
    ):
        # Parser reading change on forced reparse.
        await _write(db_session, _result_with(_item("殘字店", 100)), force=False)
        (row,) = await _transactions(db_session)
        row.note = "備註"
        await db_session.flush()

        await _write(db_session, _result_with(_item("正確商店", 100)), force=True)
        (rebuilt,) = await _transactions(db_session)
        assert (rebuilt.merchant, rebuilt.note) == ("正確商店", "備註")

        # Merchant correction applied on forced reparse.
        await _reset_db(db_session)
        result = _result_with(_item("殘字店", 100))
        await _write(db_session, result, force=False)
        (corr_row,) = await _transactions(db_session)
        corr_row.note = "備註"
        db_session.add(
            MerchantCorrection(
                bank_code="CTBC", parsed_text="殘字店", corrected_text="測試商店"
            )
        )
        await db_session.flush()

        await _write(db_session, result, force=True)
        (corr_rebuilt,) = await _transactions(db_session)
        assert (corr_rebuilt.merchant, corr_rebuilt.note) == ("測試商店", "備註")

    async def test_same_day_same_amount_disambiguation_and_row_count_change(
        self, db_session
    ):
        same_count = _result_with(
            _item("捷運", 35), _item("公車", 35), _item("捷運", 35)
        )
        await _write(db_session, same_count, force=False)
        rows = await _transactions(db_session)
        rows[1].note = "公車那筆"
        rows[2].note = "第二趟捷運"
        await db_session.flush()

        await _write(db_session, same_count, force=True)
        assert [(t.merchant, t.note) for t in await _transactions(db_session)] == [
            ("捷運", None),
            ("公車", "公車那筆"),
            ("捷運", "第二趟捷運"),
        ]

        # When row count changes, merchant text decides the match.
        await _reset_db(db_session)
        await _write(
            db_session, _result_with(_item("捷運", 35), _item("公車", 35)), force=False
        )
        rows2 = await _transactions(db_session)
        rows2[1].note = "公車那筆"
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

    async def test_unmatched_and_ambiguous_edits_are_dropped_and_logged(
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

        with caplog.at_level(logging.WARNING, logger="ccas.parser.manual_edits"):
            outcome = await _write(
                db_session,
                _result_with(_item("甲店", 100), _item("乙店", 999)),
                force=True,
            )

        assert outcome is StatementWriteOutcome.REBUILT
        assert [t.note for t in await _transactions(db_session)] == ["留得住", None]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].name == "ccas.parser.manual_edits"
        assert warnings[0].args == ("CTBC", "2026-03", 1, 2)

        # Ambiguous rows are not guessed.
        await _reset_db(db_session)
        caplog.clear()
        await _write(
            db_session,
            _result_with(_item("殘字一", 35), _item("殘字二", 35)),
            force=False,
        )
        amb_rows = await _transactions(db_session)
        amb_rows[1].note = "第二筆"
        await db_session.flush()

        with caplog.at_level(logging.WARNING, logger="ccas.parser.manual_edits"):
            await _write(
                db_session,
                _result_with(_item("新一", 35), _item("新二", 35), _item("新三", 35)),
                force=True,
            )

        assert [t.note for t in await _transactions(db_session)] == [None, None, None]
        assert [r.args for r in caplog.records if r.levelno == logging.WARNING] == [
            ("CTBC", "2026-03", 1, 1)
        ]

    async def test_year_correction_matching_and_exact_date_precedence(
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

        with caplog.at_level(logging.WARNING, logger="ccas.parser.manual_edits"):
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

        # Exact date wins over the same MM/DD of another year.
        await _reset_db(db_session)
        last_year = replace(_item("分期", 100), trans_date=date(2025, 3, 4))
        await _write(
            db_session, _result_with(last_year, _item("分期", 100)), force=False
        )
        exact_rows = await _transactions(db_session)
        exact_rows[0].note = "去年"
        exact_rows[1].note = "今年"
        await db_session.flush()

        await _write(
            db_session, _result_with(_item("分期", 100), last_year), force=True
        )
        assert [
            (t.trans_date.year, t.note) for t in await _transactions(db_session)
        ] == [(2026, "今年"), (2025, "去年")]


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
        # The unconfirmed 1day claim is carried too: its send may still be running.
        assert await _sent_reminders(db_session) == [
            (rebuilt.id, "1day"),
            (rebuilt.id, "3day"),
            (rebuilt.id, "new_bill"),
        ]
        claimed = await db_session.scalar(
            select(PaymentReminder.reminder_type).where(
                PaymentReminder.delivery_claimed_at.is_not(None)
            )
        )
        assert claimed == "1day"

    async def test_changed_statement_resets_payment_and_delivery(self, db_session):
        result = _result_with(_item("甲店", 100))
        changes = [
            ("due-date-changed", {"due_date": date(2026, 4, 30)}),
            ("total-amount-changed", {"total_amount": 99999}),
        ]
        for label, change in changes:
            await _reset_db(db_session)
            await _write(db_session, result, force=False)
            old = await _notify_and_send_reminders(db_session)
            old.is_paid = True
            await db_session.flush()

            await _write(db_session, replace(result, **change), force=True)

            rebuilt = (await db_session.execute(select(Bill))).scalar_one()
            assert rebuilt.is_paid is False, f"case {label!r}: is_paid"
            assert rebuilt.is_notified is False, f"case {label!r}: is_notified"
            assert await _sent_reminders(db_session) == [], f"case {label!r}: reminders"
