"""ESUN parse job 整合測試：成功解析寫入 Bill + Transaction，附件狀態更新。"""

import os
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import selectinload

from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.base import BankParser
from ccas.parser.candidate_gate import OcrFallbackResult
from ccas.parser.job import run_parse_job
from ccas.parser.pages import StatementPages
from ccas.parser.registry import _ParserRegistry
from ccas.parser.result import ParseResult, TransactionItem
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import (
    BankConfig,
    Base,
    Bill,
    BillForeignBalance,
    StagedAttachment,
    Transaction,
)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault("API_TOKEN", "test")


class FakeEsunParser(BankParser):
    """Fake ESUN parser that always succeeds."""

    bank_code = "ESUN"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        return True

    def parse(self, pages: StatementPages) -> ParseResult:
        return ParseResult(
            bank_code="ESUN",
            billing_month="2026-03",
            total_amount=1880,
            due_date=date(2026, 4, 15),
            transactions=(
                TransactionItem(
                    trans_date=date(2026, 3, 1),
                    merchant="全家便利商店",
                    amount=350,
                    posting_date=date(2026, 3, 3),
                    card_last4="4567",
                ),
                TransactionItem(
                    trans_date=date(2026, 3, 8),
                    merchant="蝦皮購物",
                    amount=1280,
                    posting_date=date(2026, 3, 10),
                    card_last4="4567",
                ),
                TransactionItem(
                    trans_date=date(2026, 3, 15),
                    merchant="星巴克",
                    amount=250,
                ),
            ),
        )


async def _create_test_session():
    """Create in-memory DB + session."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    return engine, session_factory


class TestEsunParseJob:
    """ESUN parse job integration tests."""

    async def test_parse_creates_bill_and_transactions(self) -> None:
        """Parse job creates Bill and Transaction records for ESUN."""
        test_registry = _ParserRegistry()
        test_registry.register(FakeEsunParser())

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-1",
                    gmail_attachment_id="att-esun-1",
                    message_date=datetime(2026, 3, 10),
                    original_filename="esun-bill.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with patch("ccas.parser.intake.registry", test_registry):
                summary = await run_parse_job(session)

            assert summary.parsed_count == 1
            assert summary.failed_count == 0
            assert summary.skipped_count == 0

            # Verify Bill record
            bills = (await session.execute(select(Bill))).scalars().all()
            assert len(bills) == 1
            assert bills[0].bank_code == "ESUN"
            assert bills[0].billing_month == "2026-03"
            assert bills[0].total_amount == 1880
            assert bills[0].due_date == date(2026, 4, 15)

            # Verify Transaction records
            txns = (await session.execute(select(Transaction))).scalars().all()
            assert len(txns) == 3
            merchants = {t.merchant for t in txns}
            assert merchants == {"全家便利商店", "蝦皮購物", "星巴克"}
            amounts = {t.amount for t in txns}
            assert amounts == {350, 1280, 250}

        await engine.dispose()

    async def test_attachment_status_updated_to_parsed(self) -> None:
        """Parse job updates attachment status to 'parsed'."""
        test_registry = _ParserRegistry()
        test_registry.register(FakeEsunParser())

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-1",
                    gmail_attachment_id="att-esun-1",
                    message_date=datetime(2026, 3, 10),
                    original_filename="esun-bill.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with patch("ccas.parser.intake.registry", test_registry):
                await run_parse_job(session)

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_attachment_id == "att-esun-1"
            )
            att = (await session.execute(stmt)).scalar_one()
            assert att.status == "parsed"
            assert att.error_reason is None

        await engine.dispose()

    async def test_real_esun_multicurrency_overpayment_persists_foreign_balances(
        self,
    ) -> None:
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 -63 -63 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "本期應繳總金額： TWD -63",
                "11/21 11/21 現金回饋折抵 TWD -63",
            ]
        )

        test_registry = _ParserRegistry()
        test_registry.register(EsunV1Parser())

        @contextmanager
        def _fake_pages(_pdf_input):
            page = MagicMock()
            page.text.return_value = text
            page.tables.return_value = []
            yield StatementPages((page,), source_name="esun.pdf")

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-mc",
                    gmail_attachment_id="att-esun-mc",
                    message_date=datetime(2025, 11, 25),
                    original_filename="esun-mc.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with (
                patch("ccas.parser.intake.registry", test_registry),
                patch("ccas.parser.intake.open_statement_pages", _fake_pages),
            ):
                summary = await run_parse_job(session)

            assert summary.parsed_count == 1
            assert summary.skipped_count == 0
            assert summary.failed_count == 0

            bills = (
                (
                    await session.execute(
                        select(Bill).options(selectinload(Bill.foreign_balances))
                    )
                )
                .scalars()
                .all()
            )
            assert len(bills) == 1
            assert bills[0].total_amount == -63
            assert bills[0].needs_review is False
            assert bills[0].review_reasons == []
            assert len(bills[0].foreign_balances) == 1
            assert bills[0].foreign_balances[0].currency == "JPY"
            assert bills[0].foreign_balances[0].total_amount == Decimal("6000.00")
            assert bills[0].foreign_balances[0].min_payment == Decimal("3500.00")

            att = (
                await session.execute(
                    select(StagedAttachment).where(
                        StagedAttachment.gmail_attachment_id == "att-esun-mc"
                    )
                )
            ).scalar_one()
            assert att.status == "parsed"

        await engine.dispose()

    async def test_force_reparse_replaces_foreign_balances_without_stale_rows(
        self,
    ) -> None:
        first_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 -63 -63 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "EUR 0.00 10.50 10.50 5.00",
                "本期應繳總金額： TWD -63",
                "11/21 11/21 現金回饋折抵 TWD -63",
            ]
        )
        second_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 -63 -63 0",
                "USD 0.00 12.34 12.34 5.00",
                "本期應繳總金額： TWD -63",
                "11/21 11/21 現金回饋折抵 TWD -63",
            ]
        )

        test_registry = _ParserRegistry()
        test_registry.register(EsunV1Parser())
        current_text = [first_text]

        @contextmanager
        def _fake_pages(_pdf_input):
            page = MagicMock()
            page.text.return_value = current_text[0]
            page.tables.return_value = []
            yield StatementPages((page,), source_name="esun.pdf")

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-reparse",
                    gmail_attachment_id="att-esun-reparse",
                    message_date=datetime(2025, 11, 25),
                    original_filename="esun-reparse.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with (
                patch("ccas.parser.intake.registry", test_registry),
                patch("ccas.parser.intake.open_statement_pages", _fake_pages),
            ):
                first_summary = await run_parse_job(session)
                assert first_summary.parsed_count == 1

                current_text[0] = second_text
                second_summary = await run_parse_job(
                    session, options=PipelineOptions(force=True)
                )
                assert second_summary.parsed_count == 1

            all_foreign = (
                (await session.execute(select(BillForeignBalance))).scalars().all()
            )
            assert len(all_foreign) == 1
            assert all_foreign[0].currency == "USD"
            assert all_foreign[0].total_amount == Decimal("12.34")
            assert all_foreign[0].min_payment == Decimal("5.00")

        await engine.dispose()

    async def test_real_esun_unreadable_total_with_notice_fails_instead_of_skipping(
        self,
    ) -> None:
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "本期應繳總金額： 新台幣 5,000",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
            ]
        )

        test_registry = _ParserRegistry()
        test_registry.register(EsunV1Parser())

        @contextmanager
        def _fake_pages(_pdf_input):
            page = MagicMock()
            page.text.return_value = text
            page.tables.return_value = []
            yield StatementPages((page,), source_name="esun.pdf")

        async def _no_ocr(self, pdf_path, candidates):
            return OcrFallbackResult(None, error="OCR 未產出文字")

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-bad",
                    gmail_attachment_id="att-esun-bad",
                    message_date=datetime(2026, 10, 25),
                    original_filename="esun-bad.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with (
                patch("ccas.parser.intake.registry", test_registry),
                patch("ccas.parser.intake.open_statement_pages", _fake_pages),
                patch(
                    "ccas.parser.intake._DefaultOcrFallback.parse",
                    _no_ocr,
                ),
            ):
                summary = await run_parse_job(session)

            assert summary.parsed_count == 0
            assert summary.skipped_count == 0
            assert summary.failed_count == 1

            att = (
                await session.execute(
                    select(StagedAttachment).where(
                        StagedAttachment.gmail_attachment_id == "att-esun-bad"
                    )
                )
            ).scalar_one()
            assert att.status == "parse_failed"

        await engine.dispose()

    async def test_real_esun_true_zero_balance_is_skipped(self) -> None:
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "JPY 0.00 0.00 0.00 0.00",
                "本期應繳總金額： TWD 0",
            ]
        )

        test_registry = _ParserRegistry()
        test_registry.register(EsunV1Parser())

        @contextmanager
        def _fake_pages(_pdf_input):
            page = MagicMock()
            page.text.return_value = text
            page.tables.return_value = []
            yield StatementPages((page,), source_name="esun.pdf")

        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="ESUN",
                    bank_name="玉山銀行",
                    gmail_filter="from:esun",
                    active_parser_version="v1",
                )
            )
            session.add(
                StagedAttachment(
                    bank_code="ESUN",
                    gmail_message_id="msg-esun-zero",
                    gmail_attachment_id="att-esun-zero",
                    message_date=datetime(2026, 10, 25),
                    original_filename="esun-zero.pdf",
                    staged_path="/tmp/esun.pdf",
                    status="decrypted",
                )
            )
            await session.commit()

            with (
                patch("ccas.parser.intake.registry", test_registry),
                patch("ccas.parser.intake.open_statement_pages", _fake_pages),
            ):
                summary = await run_parse_job(session)

            assert summary.parsed_count == 0
            assert summary.skipped_count == 1
            assert summary.failed_count == 0

            att = (
                await session.execute(
                    select(StagedAttachment).where(
                        StagedAttachment.gmail_attachment_id == "att-esun-zero"
                    )
                )
            ).scalar_one()
            assert att.status == "parse_skipped"

        await engine.dispose()
