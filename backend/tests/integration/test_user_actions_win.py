"""A user action that reported success is not undone (ADR-0008).

Each test forces one interleaving of two sessions on one SQLite file. Where the
second side must wait for the first one's write lock, the first side stays
paused for ``_CHANCE_SECONDS`` so the second gets a chance to run.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import ccas.cli as cli_module
import ccas.parser.intake as intake_module
from ccas.api.routers import (
    bills,
    budgets,
    reminders_settings,
    rules,
    transactions_edit,
)
from ccas.api.routers import staged_attachments as staged_router
from ccas.api.schemas import (
    BillUpdateRequest,
    BudgetUpdateRequest,
    ClassificationRuleUpdateRequest,
    TransactionUpdateRequest,
)
from ccas.classifier.decision import Classifier
from ccas.classifier.job import (
    run_classify_job,
    run_reclassify_job,
)
from ccas.decryptor import job as decrypt_job
from ccas.decryptor import staging as decryptor_staging
from ccas.decryptor.decrypt import DecryptResult
from ccas.ingestor.lifecycle import (
    FetchExpiredError,
    StagedSource,
    StagingDisposition,
    stage_source,
)
from ccas.outbox import PaymentReminderClaim
from ccas.parser import staging as parser_staging
from ccas.parser.candidate_gate import Accepted
from ccas.parser.intake import ParserIntake, ParseSummary
from ccas.parser.result import ParseResult, TransactionItem
from ccas.pipeline.options import PipelineOptions
from ccas.scheduler import reminders
from ccas.services import merchant_corrections, staged_attachments
from ccas.shared.payment_rows import TransactionKind
from ccas.shared.schema_literals import ReminderChannelLiteral
from ccas.storage import bank_credentials
from ccas.storage.database import _set_sqlite_wal
from ccas.storage.models import (
    BankConfig,
    BankLoginCredential,
    BankSecret,
    Base,
    Bill,
    Budget,
    BudgetScope,
    Category,
    MerchantCorrection,
    PatternType,
    PaymentReminder,
    PipelineRun,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
    StagedAttachment,
    StagedAttachmentStatus,
    Transaction,
    UserClassificationRule,
)
from ccas.storage.paths import build_staged_path, staged_path_for_storage
from ccas.storage.write_transaction import write_transaction
from scripts import dedupe_staged_attachments, migrate_staging_paths
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS

_CHANCE_SECONDS = 0.5
"""How long the other side gets to run while the first one is paused."""

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def factory(tmp_path: Path) -> AsyncIterator[Factory]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/ccas.db")
    event.listen(engine.sync_engine, "connect", _set_sqlite_wal)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class Pause:
    """Stop one coroutine at a chosen point until ``release``."""

    def __init__(self) -> None:
        self._reached = asyncio.Event()
        self._released = asyncio.Event()

    async def here(self) -> None:
        if self._reached.is_set():
            return
        self._reached.set()
        await asyncio.wait_for(self._released.wait(), HANG_GUARD_SECONDS)

    def after(
        self, call: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def paused(*args: Any, **kwargs: Any) -> Any:
            result = await call(*args, **kwargs)
            await self.here()
            return result

        return paused

    def before(
        self, call: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def paused(*args: Any, **kwargs: Any) -> Any:
            await self.here()
            return await call(*args, **kwargs)

        return paused

    async def interleave(
        self, first: Awaitable[Any], second: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, Any]:
        """Run ``second`` while ``first`` is paused; return both outcomes.

        An outcome is the return value or the raised exception.
        """
        first_task = asyncio.ensure_future(first)
        reached = asyncio.ensure_future(self._reached.wait())
        await asyncio.wait(
            {first_task, reached},
            timeout=HANG_GUARD_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert reached.done(), f"first side never paused: {first_task}"
        second_task = asyncio.ensure_future(second())
        await asyncio.wait({second_task}, timeout=_CHANCE_SECONDS)
        self._released.set()
        first_out, second_out = await asyncio.wait_for(
            asyncio.gather(first_task, second_task, return_exceptions=True),
            HANG_GUARD_SECONDS,
        )
        return first_out, second_out


async def _add(factory: Factory, *rows: Any) -> None:
    async with factory() as session:
        session.add_all(rows)
        await session.commit()


async def _one[T](factory: Factory, model: type[T], *where: Any) -> T | None:
    async with factory() as session:
        return await session.scalar(select(model).where(*where))


async def _all[T](factory: Factory, model: type[T]) -> list[T]:
    async with factory() as session:
        return list(await session.scalars(select(model)))


async def _call(factory: Factory, handler: Callable[..., Awaitable[Any]], *args: Any):
    async with factory() as session:
        return await handler(*args, session)


def _ok(outcome: Any) -> Any:
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def _bill(**values: Any) -> Bill:
    return Bill(
        **{
            "id": 1,
            "bank_code": "CTBC",
            "billing_month": "2026-03",
            "total_amount": 5000,
            "due_date": date(2026, 4, 15),
            **values,
        }
    )


def _txn(txn_id: int, merchant: str = "星巴克", **values: Any) -> Transaction:
    return Transaction(
        **{
            "id": txn_id,
            "bill_id": 1,
            "trans_date": date(2026, 3, txn_id),
            "merchant": merchant,
            "amount": 100 * txn_id,
            **values,
        }
    )


def _category(name: str = "交通") -> Category:
    return Category(category=name, keyword=f"kw-{name}")


def _attachment(**values: Any) -> StagedAttachment:
    return StagedAttachment(
        **{
            "id": 1,
            "bank_code": "CTBC",
            "gmail_message_id": "msg",
            "gmail_part_id": "1",
            "gmail_attachment_id": "att",
            "message_date": datetime(2026, 3, 20),
            "original_filename": "s.pdf",
            "staged_path": None,
            "status": StagedAttachmentStatus.FAILED,
            **values,
        }
    )


# -- classification ----------------------------------------------------------


@pytest.mark.parametrize("job", [run_classify_job, run_reclassify_job])
async def test_category_edit_during_classification_is_kept(
    factory: Factory, job: Callable[..., Awaitable[Any]]
) -> None:
    await _add(factory, _category(), _bill(), _txn(1, category=None), _txn(2))
    pause = Pause()

    async with factory() as session:
        classifier = await Classifier.load(session)
        await session.commit()
        classifier.decide = pause.after(classifier.decide)  # type: ignore[method-assign]
        category = await _one(factory, Category, Category.category == "交通")
        assert category is not None

        summary, edited = await pause.interleave(
            job(session, classifier=classifier),
            lambda: _call(
                factory,
                transactions_edit.update_transaction,
                1,
                TransactionUpdateRequest(category_id=category.id),
            ),
        )

    _ok(edited)
    stored = await _one(factory, Transaction, Transaction.id == 1)
    assert stored is not None
    assert (stored.category, stored.manual_category_override) == ("交通", True)
    assert _ok(summary).classified_count == 1
    assert _ok(summary).skipped_count == 1


# -- ingestion ---------------------------------------------------------------


@pytest.mark.parametrize("fails", [False, True])
async def test_attachment_ignored_during_download_is_left_alone(
    factory: Factory, tmp_path: Path, fails: bool
) -> None:
    staging = str(tmp_path / "staging")
    old = build_staged_path(staging, "CTBC", "msg", "s.pdf")
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    stored_path = staged_path_for_storage(staging, old)
    await _add(factory, _attachment(staged_path=stored_path))
    pause = Pause()

    async def acquire() -> bytes:
        await pause.here()
        if fails:
            raise FetchExpiredError("gone", error_reason="expired")
        return b"new"

    async def ignore() -> None:
        async with factory() as session:
            await staged_attachments.set_ignored(session, [1], ignored=True)
            await session.commit()

    source = StagedSource("CTBC", "msg", "1", "att", datetime(2026, 3, 20), "s.pdf")
    async with factory() as session:
        result, ignored = await pause.interleave(
            stage_source(session, staging, source, acquire), ignore
        )

    _ok(ignored)
    assert _ok(result).disposition == StagingDisposition.SKIPPED
    rows = await _all(factory, StagedAttachment)
    assert [(r.id, r.status, r.ignored_at is not None) for r in rows] == [
        (1, StagedAttachmentStatus.FAILED, True)
    ]
    assert old.read_bytes() == b"old"


async def test_attachment_ignored_during_decryption_is_left_alone(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(
        factory,
        _attachment(status=StagedAttachmentStatus.DECRYPT_FAILED, staged_path="a.pdf"),
    )
    pause = Pause()
    settings = build_test_settings()
    monkeypatch.setattr(decrypt_job, "get_settings", lambda: settings)
    monkeypatch.setattr(
        decrypt_job, "resolve_staged_path", lambda _root, raw: Path(raw)
    )

    async def decrypt(*_args: Any, **_kwargs: Any) -> DecryptResult:
        await pause.here()
        return DecryptResult(needed_decryption=True)

    monkeypatch.setattr(decrypt_job, "decrypt_pdf_multi", decrypt)

    async def ignore() -> None:
        async with factory() as session:
            await staged_attachments.set_ignored(session, [1], ignored=True)
            await session.commit()

    async with factory() as session:
        summary, ignored = await pause.interleave(
            decrypt_job.run_decryption_job(session, PipelineOptions(force=True)),
            ignore,
        )

    _ok(ignored)
    assert (_ok(summary).decrypted_count, _ok(summary).skipped_count) == (0, 1)
    row = await _one(factory, StagedAttachment)
    assert row is not None
    assert row.status == StagedAttachmentStatus.DECRYPT_FAILED


# -- parsing -----------------------------------------------------------------


def _parse_result(*merchants: str, total: int = 5000) -> ParseResult:
    return ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=total,
        due_date=date(2026, 4, 15),
        transactions=tuple(
            TransactionItem(
                trans_date=date(2026, 3, day), merchant=merchant, amount=100 * day
            )
            for day, merchant in enumerate(merchants or ("星巴克", "全聯"), start=1)
        ),
    )


class Parsing:
    """The real parse job over one attachment; only the PDF work is replaced."""

    def __init__(
        self,
        factory: Factory,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
        result: ParseResult,
    ) -> None:
        self.factory = factory
        self.result = result
        self.during_parse: Callable[[], Awaitable[None]] | None = None
        path = build_staged_path(str(root), "CTBC", "msg", "s.pdf")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"%PDF-1.4")
        self.stored_path = staged_path_for_storage(str(root), path)
        monkeypatch.setattr(intake_module, "read_statement_pdf", lambda *_: b"pdf")
        registry = MagicMock()
        registry.resolve.return_value = []
        self.intake = ParserIntake(
            staging_root=str(root),
            master_key_manager=MagicMock(),
            timeout=HANG_GUARD_SECONDS,
            registry=registry,
        )

        async def evaluate(*_args: Any, **_kwargs: Any) -> Accepted:
            if self.during_parse is not None:
                await self.during_parse()
            return Accepted(self.result)

        monkeypatch.setattr(self.intake, "_evaluate_pdf", evaluate)

    async def run(self, *, force: bool = False) -> ParseSummary:
        async with self.factory() as session:
            return await self.intake.run(session, PipelineOptions(force=force))


async def test_attachment_ignored_during_parsing_is_left_alone(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsing = Parsing(factory, tmp_path, monkeypatch, _parse_result())
    await _add(
        factory,
        _attachment(
            status=StagedAttachmentStatus.PARSE_FAILED,
            staged_path=parsing.stored_path,
        ),
    )
    pause = Pause()
    parsing.during_parse = pause.here

    async def ignore() -> None:
        async with factory() as session:
            await staged_attachments.set_ignored(session, [1], ignored=True)
            await session.commit()

    summary, ignored = await pause.interleave(parsing.run(force=True), ignore)

    _ok(ignored)
    assert (_ok(summary).parsed_count, _ok(summary).skipped_count) == (0, 1)
    row = await _one(factory, StagedAttachment)
    assert row is not None
    assert row.status == StagedAttachmentStatus.PARSE_FAILED
    assert await _all(factory, Bill) == []


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("fetch", "status"),
    [
        (parser_staging.fetch_parseable_attachments, "parse_failed"),
        (parser_staging.fetch_parseable_attachments, "decrypted"),
        (decryptor_staging.fetch_pending_attachments, "decrypt_failed"),
        (decryptor_staging.fetch_pending_attachments, "staged"),
    ],
)
async def test_ignored_attachment_is_not_selected_until_restored(
    factory: Factory, fetch: Callable[..., Awaitable[Any]], status: str, force: bool
) -> None:
    await _add(
        factory,
        _attachment(id=1, status=status, ignored_at=datetime(2026, 3, 2)),
        _attachment(id=2, status=status, gmail_part_id="2", gmail_attachment_id="a2"),
    )

    async def selected() -> set[int]:
        async with factory() as session:
            return {
                row.id for row in await fetch(session, PipelineOptions(force=force))
            }

    before = await selected()
    async with factory() as session:
        await staged_attachments.set_ignored(session, [1], ignored=False)
    after = await selected()

    picked = force or not status.endswith("_failed")
    assert (before, after) == (({2}, {1, 2}) if picked else (set(), set()))


async def _parsed_bill(
    factory: Factory,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Parsing:
    """A bill with two transactions, created by the parse job itself."""
    parsing = Parsing(factory, root, monkeypatch, _parse_result())
    await _add(
        factory,
        _category(),
        _attachment(
            status=StagedAttachmentStatus.DECRYPTED, staged_path=parsing.stored_path
        ),
    )
    assert (await parsing.run()).parsed_count == 1
    return parsing


@pytest.mark.parametrize("action", ["paid", "note"])
async def test_user_action_during_forced_reparse_is_kept(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    parsing = await _parsed_bill(factory, tmp_path, monkeypatch)
    bill = await _one(factory, Bill)
    txn = await _one(factory, Transaction, Transaction.merchant == "星巴克")
    assert bill is not None and txn is not None
    pause = Pause()
    # The rebuild has read what the user changed and not yet deleted the bill.
    capture = intake_module.staging._BillRebuildSnapshot.capture
    monkeypatch.setattr(
        intake_module.staging._BillRebuildSnapshot, "capture", pause.after(capture)
    )

    def act() -> Awaitable[Any]:
        if action == "paid":
            return _call(
                factory, bills.update_bill, bill.id, BillUpdateRequest(is_paid=True)
            )
        return _call(
            factory,
            transactions_edit.update_transaction,
            txn.id,
            TransactionUpdateRequest(note="保留"),
        )

    summary, acted = await pause.interleave(parsing.run(force=True), act)

    assert _ok(summary).parsed_count == 1
    stored_bill = await _one(factory, Bill)
    assert stored_bill is not None and stored_bill.id == bill.id
    if action == "paid":
        _ok(acted)
        assert stored_bill.is_paid
    else:
        # The transaction was replaced: the edit is refused, not reported saved.
        assert isinstance(acted, HTTPException) and acted.status_code == 409


async def test_stale_transaction_id_after_reparse_is_refused(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsing = await _parsed_bill(factory, tmp_path, monkeypatch)
    before = [t.id for t in await _all(factory, Transaction)]
    parsing.result = _parse_result("家樂福", "中油")
    await parsing.run(force=True)

    after = {t.id: t.note for t in await _all(factory, Transaction)}
    assert min(after) > max(before)
    for stale in before:
        with pytest.raises(HTTPException) as refused:
            await _call(
                factory,
                transactions_edit.update_transaction,
                stale,
                TransactionUpdateRequest(note="stale"),
            )
        assert refused.value.status_code == 409
        assert refused.value.detail == "帳單已重新解析，請重新整理後再試"
    assert {t.id: t.note for t in await _all(factory, Transaction)} == after
    with pytest.raises(HTTPException) as missing:
        await _call(
            factory,
            transactions_edit.update_transaction,
            max(after) + 1,
            TransactionUpdateRequest(note="x"),
        )
    assert missing.value.status_code == 404


@pytest.mark.parametrize("same_statement", [True, False])
async def test_delivery_in_progress_across_a_reparse(
    factory: Factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_statement: bool,
) -> None:
    parsing = await _parsed_bill(factory, tmp_path, monkeypatch)
    bill = await _one(factory, Bill)
    assert bill is not None
    claim = PaymentReminderClaim(bill.id, "new_bill")
    async with factory() as session:
        assert await claim.acquire(session)

    if not same_statement:
        parsing.result = _parse_result(total=9999)
    await parsing.run(force=True)

    async with factory() as session:
        await claim.confirm(session)

    stored = await _one(factory, Bill)
    assert stored is not None and stored.id == bill.id
    records = await _all(factory, PaymentReminder)
    if same_statement:
        assert [(r.bill_id, r.delivery_claimed_at) for r in records] == [
            (bill.id, None)
        ]
        assert stored.is_notified
        async with factory() as session:
            assert not await claim.acquire(session)
    else:
        assert records == []
        assert not stored.is_notified


async def test_correction_deleted_during_parsing_leaves_no_corrected_row(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsing = await _parsed_bill(factory, tmp_path, monkeypatch)
    async with factory() as session:
        applied = await merchant_corrections.create_correction(
            session, bank_code="CTBC", parsed_text="星巴克", corrected_text="Starbucks"
        )
        correction_id = applied.correction.id
    await _add(
        factory,
        _attachment(
            id=2,
            gmail_message_id="msg2",
            status=StagedAttachmentStatus.DECRYPTED,
            staged_path=parsing.stored_path,
        ),
    )
    parsing.result = replace(parsing.result, billing_month="2026-04")
    pause = Pause()
    # The delete has read the rows it will revert and not yet committed.
    monkeypatch.setattr(Classifier, "load", pause.before(Classifier.load))

    async def delete() -> None:
        async with factory() as session:
            await merchant_corrections.delete_correction(session, correction_id)

    deleted, summary = await pause.interleave(delete(), parsing.run)

    _ok(deleted)
    assert _ok(summary).parsed_count == 1
    assert await _all(factory, MerchantCorrection) == []
    stored = await _all(factory, Transaction)
    assert sorted(t.merchant for t in stored) == sorted(["星巴克", "全聯"] * 2)


# -- user against user -------------------------------------------------------


def _pause_at_commit(
    pause: Pause, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "commit", pause.before(session.commit))


async def test_rule_regex_check_holds_for_what_is_stored(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(
        factory,
        _category(),
        UserClassificationRule(
            id=1, pattern="abc", pattern_type=PatternType.KEYWORD, category_id=1
        ),
    )
    pause = Pause()
    async with factory() as session:
        _pause_at_commit(pause, session, monkeypatch)
        outcomes = await pause.interleave(
            rules.update_rule(
                1, ClassificationRuleUpdateRequest(pattern_type="regex"), session
            ),
            lambda: _call(
                factory,
                rules.update_rule,
                1,
                # A nested quantifier is harmless as a keyword.
                ClassificationRuleUpdateRequest(
                    pattern="(a+)+", pattern_type="keyword"
                ),
            ),
        )

    for outcome in outcomes:
        _ok(outcome)
    stored = await _one(factory, UserClassificationRule)
    assert stored is not None
    assert (stored.pattern, stored.pattern_type) == ("(a+)+", "keyword")


async def test_budget_scope_check_holds_for_what_is_stored(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(
        factory,
        _category("交通"),
        _category("餐飲"),
        BankConfig(bank_code="CTBC", bank_name="x", gmail_filter="from:x"),
        Budget(
            id=1,
            scope=BudgetScope.MONTHLY_CATEGORY,
            scope_ref="餐飲",
            amount_ntd=1000,
        ),
    )
    pause = Pause()
    async with factory() as session:
        _pause_at_commit(pause, session, monkeypatch)
        outcomes = await pause.interleave(
            budgets.update_budget(1, BudgetUpdateRequest(scope_ref="交通"), session),
            lambda: _call(
                factory,
                budgets.update_budget,
                1,
                BudgetUpdateRequest(scope="monthly_bank", scope_ref="CTBC"),
            ),
        )

    for outcome in outcomes:
        _ok(outcome)
    stored = await _one(factory, Budget)
    assert stored is not None
    assert (stored.scope, stored.scope_ref) == ("monthly_bank", "CTBC")


async def test_double_retry_submits_one_run(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(factory, _attachment())
    queue = MagicMock()
    queue.enqueue.return_value = "job"
    monkeypatch.setattr(staged_router, "get_redis_client", MagicMock())
    monkeypatch.setattr(staged_router, "Queue", MagicMock())
    monkeypatch.setattr(staged_router, "RqPipelineQueue", lambda _: queue)
    pause = Pause()
    async with factory() as session:
        _pause_at_commit(pause, session, monkeypatch)
        first, second = await pause.interleave(
            staged_router.retry_attachment(1, session),
            lambda: _call(factory, staged_router.retry_attachment, 1),
        )

    _ok(first)
    assert isinstance(second, HTTPException) and second.status_code == 409
    assert len(await _all(factory, PipelineRun)) == 1
    assert queue.enqueue.call_count == 1


async def test_two_first_reminder_settings_saves(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(factory, _bill())
    pause = Pause()

    def body(channel: ReminderChannelLiteral) -> Any:
        return reminders_settings._ValidatedUpdate(channel=channel)

    async with factory() as session:
        _pause_at_commit(pause, session, monkeypatch)
        outcomes = await pause.interleave(
            reminders_settings.update_reminder_setting(1, body("both"), session),
            lambda: _call(
                factory,
                reminders_settings.update_reminder_setting,
                1,
                body("ui_banner"),
            ),
        )

    for outcome in outcomes:
        _ok(outcome)
    stored = await _one(factory, ReminderSetting)
    assert stored is not None and stored.channel == ReminderChannel.UI_BANNER


# -- reminders and secrets ---------------------------------------------------


async def test_bill_paid_before_the_claim_gets_no_reminder(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = date(2026, 4, 12)
    await _add(
        factory,
        _bill(due_date=today + timedelta(days=3)),
        ReminderSetting(
            bill_id=1, enabled=True, days_before=[3], channel=ReminderChannel.BOTH
        ),
    )
    sent: list[str] = []

    async def transport(text: str) -> None:
        sent.append(text)

    plan = reminders.plan_due_reminders

    async def plan_then_pay(session: AsyncSession, day: date) -> Any:
        result = await plan(session, day)
        await _call(factory, bills.update_bill, 1, BillUpdateRequest(is_paid=True))
        return result

    monkeypatch.setattr(reminders, "plan_due_reminders", plan_then_pay)

    async with factory() as session:
        stats = await reminders.send_payment_reminders(
            session, today=today, outbox=reminders.Outbox(session, transport)
        )

    assert sent == []
    assert stats == {"sent": 0, "skipped": 2, "banners": 0}
    assert await _all(factory, PaymentReminder) == []
    assert await _all(factory, ReminderBanner) == []


@pytest.mark.parametrize("kind", ["password", "login"])
async def test_env_import_keeps_an_entry_stored_meanwhile(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    settings = build_test_settings(
        pdf_password_overrides={"CTBC": "env", "ESUN": "env"},
        bank_credential_overrides={
            ("FUBON", "NATIONAL_ID"): "env",
            ("FUBON", "ROC_BIRTHDAY"): "env",
        },
    )
    monkeypatch.setattr(
        type(settings.master_key_manager), "encrypt", lambda _self, value: value
    )
    if kind == "password":
        name = "_pdf_password_db_codes"
        stored_by_user: Any = BankSecret(bank_code="CTBC", encrypted_password="user")
    else:
        name = "_login_credential_db_keys"
        stored_by_user = BankLoginCredential(
            bank_code="FUBON", credential_key="NATIONAL_ID", encrypted_value="user"
        )
    read = getattr(bank_credentials, name)

    async def read_then_user_stores(session: AsyncSession) -> Any:
        result = await read(session)
        await _add(factory, stored_by_user)
        return result

    monkeypatch.setattr(bank_credentials, name, read_then_user_stores)

    async with factory() as session:
        if kind == "password":
            report = await bank_credentials.import_pdf_passwords_from_env(
                session, settings
            )
        else:
            report = await bank_credentials.import_login_credentials_from_env(
                session, settings
            )

    assert report.skipped_already_in_db == 1
    if kind == "password":
        assert report.imported == ("ESUN",)
        rows = await _all(factory, BankSecret)
        assert {r.bank_code: r.encrypted_password for r in rows} == {
            "CTBC": "user",
            "ESUN": "env",
        }
    else:
        assert report.imported == ("FUBON_ROC_BIRTHDAY",)
        rows = await _all(factory, BankLoginCredential)
        assert {r.credential_key: r.encrypted_value for r in rows} == {
            "NATIONAL_ID": "user",
            "ROC_BIRTHDAY": "env",
        }


# -- maintenance commands -----------------------------------------------------
# Run in this process: the write guard does not see a child process, and it
# attributes what ``backend/scripts`` writes to the test that called it.


def _misclassified_row() -> tuple[Bill, Transaction]:
    return (
        _bill(bank_code="CATHAY"),
        _txn(
            1,
            "本行自勤扣繳",
            amount=-30,
            kind=TransactionKind.INSTALLMENT_PRINCIPAL,
        ),
    )


async def test_correction_saved_during_cli_reclassify_is_kept(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(factory, *_misclassified_row())
    pause = Pause()

    async def reclassify() -> None:
        async with factory() as session:
            # Every row is read and the new kind decided, nothing committed.
            _pause_at_commit(pause, session, monkeypatch)
            await cli_module._reclassify_transactions(session, apply_changes=True)

    async def correct() -> None:
        async with factory() as session:
            await merchant_corrections.create_correction(
                session,
                bank_code="CATHAY",
                parsed_text="本行自勤扣繳",
                corrected_text="本行自動扣繳",
            )

    reclassified, corrected = await pause.interleave(reclassify(), correct)

    _ok(reclassified)
    _ok(corrected)
    [row] = await _all(factory, Transaction)
    assert (row.merchant, row.kind) == ("本行自動扣繳", TransactionKind.PAYMENT)


async def test_cli_reclassify_preview_takes_no_write_lock(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(factory, *_misclassified_row())

    def refuse(_session: AsyncSession) -> Any:
        raise AssertionError("the preview asked for the write lock")

    monkeypatch.setattr(cli_module, "write_transaction", refuse, raising=False)

    async with factory() as session:
        counts = await cli_module._reclassify_transactions(session, apply_changes=False)

    assert counts == {"installment_principal -> spending": 1}
    [row] = await _all(factory, Transaction)
    assert row.kind == TransactionKind.INSTALLMENT_PRINCIPAL


def _script_settings(factory: Factory, **values: Any) -> Callable[[], Any]:
    url = factory.kw["bind"].url.render_as_string(hide_password=False)
    return lambda: SimpleNamespace(database_url=url, **values)


@pytest.mark.parametrize(
    ("paused_planning", "remaining_ids"),
    [
        # The printed plan is stale: the store goes first and the script plans again.
        (1, [3]),
        # The script holds the write lock: the store waits until the delete is done.
        (2, [2, 3]),
    ],
    ids=["after_printed_plan", "while_deleting"],
)
async def test_dedupe_keeps_the_file_of_a_row_stored_meanwhile(
    factory: Factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paused_planning: int,
    remaining_ids: list[int],
) -> None:
    (tmp_path / "CTBC").mkdir()
    old_file, new_file = tmp_path / "CTBC" / "old.pdf", tmp_path / "CTBC" / "new.pdf"
    old_file.write_bytes(b"old")
    new_file.write_bytes(b"new")
    await _add(
        factory,
        _attachment(id=1, staged_path="CTBC/old.pdf"),
        _attachment(
            id=2,
            gmail_part_id="2",
            gmail_attachment_id="a2",
            staged_path="CTBC/new.pdf",
        ),
    )
    monkeypatch.setattr(
        dedupe_staged_attachments,
        "get_settings",
        _script_settings(factory, staging_dir=str(tmp_path)),
    )
    pause = Pause()
    collect = dedupe_staged_attachments._collect_duplicate_plan
    plannings = 0

    async def collect_then_maybe_pause(session: AsyncSession) -> Any:
        nonlocal plannings
        plan = await collect(session)
        plannings += 1
        if plannings == paused_planning:
            await pause.here()
        return plan

    monkeypatch.setattr(dedupe_staged_attachments, "_print_plan", lambda *_args: None)
    monkeypatch.setattr(
        dedupe_staged_attachments, "_collect_duplicate_plan", collect_then_maybe_pause
    )

    async def download_again() -> None:
        async with factory() as session:
            async with write_transaction(session):
                old_file.write_bytes(b"again")
                session.add(
                    _attachment(
                        id=3,
                        gmail_part_id="3",
                        gmail_attachment_id="a3",
                        staged_path="CTBC/old.pdf",
                    )
                )

    args = argparse.Namespace(apply=True, keep_files=False)
    deduped, downloaded = await pause.interleave(
        dedupe_staged_attachments.main_async(args), download_again
    )

    _ok(deduped)
    _ok(downloaded)
    assert old_file.exists()
    stored = await _all(factory, StagedAttachment)
    assert sorted(row.id for row in stored) == remaining_ids


async def test_staging_path_migration_loses_no_concurrent_write(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(factory, _attachment(staged_path="/data/staging/CTBC/a.pdf"))
    database = tmp_path / "ccas.db"
    refused: list[bool] = []
    connect = sqlite3.connect

    def store_new_path() -> None:
        other = connect(database, timeout=0)
        try:
            other.execute("UPDATE staged_attachments SET staged_path = 'CTBC/new.pdf'")
            other.commit()
            refused.append(False)
        except sqlite3.OperationalError:
            refused.append(True)
        finally:
            other.close()

    def connect_and_watch(path: str) -> sqlite3.Connection:
        connection = connect(path)

        def before_statement(statement: str) -> None:
            if statement.startswith("UPDATE") and not refused:
                store_new_path()

        connection.set_trace_callback(before_statement)
        return connection

    monkeypatch.setattr(migrate_staging_paths.sqlite3, "connect", connect_and_watch)

    migrate_staging_paths.migrate(database)

    monkeypatch.undo()
    [row] = await _all(factory, StagedAttachment)
    # Either the other write waited for the migration, or it has to survive it.
    assert refused == [True] or row.staged_path == "CTBC/new.pdf"
