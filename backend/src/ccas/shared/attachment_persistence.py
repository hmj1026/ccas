"""Commit one statement attachment at a time and isolate item failures.

Decryption and parsing run outside any transaction; each result is then written
through :func:`attachment_write`, so a user action taken meanwhile wins
(ADR-0008).
"""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.shared.progress import ProgressReporter
from ccas.storage.models import StagedAttachment
from ccas.storage.write_transaction import write_transaction

logger = logging.getLogger(__name__)


def _left_alone(current: StagedAttachment | None, *, was_ignored: bool) -> bool:
    """Gone, or ignored by the user since the stage selected it."""
    return current is None or (current.ignored_at is not None and not was_ignored)


@asynccontextmanager
async def attachment_write(
    session: AsyncSession, attachment_id: int, *, was_ignored: bool
) -> AsyncIterator[StagedAttachment | None]:
    """Write transaction on the reloaded attachment.

    Yields ``None`` when the attachment is gone or was ignored since it was
    selected (``was_ignored`` is its state then); write nothing in that case.
    """
    async with write_transaction(session):
        current = await session.get(StagedAttachment, attachment_id)
        if _left_alone(current, was_ignored=was_ignored):
            logger.info("帳單附件已刪除或忽略，不更動：id=%d", attachment_id)
            current = None
        yield current


async def persist_attachment_batch[T](
    session: AsyncSession,
    attachments: Sequence[StagedAttachment],
    stage: Literal["decrypt", "parse"],
    reporter: ProgressReporter,
    *,
    process: Callable[[StagedAttachment], Awaitable[T]],
    record_failure: Callable[[StagedAttachment, str], Awaitable[None]],
    accept: Callable[[T], None],
    skip: Callable[[], None],
    errors: list[str],
) -> int:
    """Run ``process`` for each attachment; return how many raised.

    ``process`` and ``record_failure`` write through :func:`attachment_write`.
    ``skip`` counts an attachment that was gone or ignored before its turn.
    """
    items = [
        (row.id, f"{row.bank_code}/{row.original_filename}", row.ignored_at is not None)
        for row in attachments
    ]
    failed = 0
    for processed, (row_id, label, was_ignored) in enumerate(items, start=1):
        try:
            row = await session.get(StagedAttachment, row_id)
            if row is None or _left_alone(row, was_ignored=was_ignored):
                skip()
                continue
            outcome = await process(row)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            failed += 1
            message = (
                f"{stage} persistence failed ({label}): {type(exc).__name__}: {exc}"
            )
            errors.append(message)
            logger.exception(
                "%s item failed unexpectedly (%s); rolled back, continuing",
                stage,
                label,
            )
            try:
                row = await session.get(StagedAttachment, row_id)
                if row is not None and not _left_alone(row, was_ignored=was_ignored):
                    await record_failure(row, message)
                    await session.commit()
            except Exception:
                await session.rollback()
                logger.exception(
                    "%s failure status could not be saved (%s)", stage, label
                )
        else:
            accept(outcome)
        finally:
            try:
                await reporter.stage_item_done(stage, processed=processed)
            except Exception:
                logger.warning(
                    "%s progress reporting failed (%d)", stage, processed, exc_info=True
                )
    return failed
