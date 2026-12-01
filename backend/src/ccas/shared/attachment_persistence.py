"""Commit one statement attachment at a time and isolate item failures."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.shared.progress import ProgressReporter
from ccas.storage.models import StagedAttachment

logger = logging.getLogger(__name__)


async def persist_attachment_batch[T](
    session: AsyncSession,
    attachments: Sequence[StagedAttachment],
    stage: Literal["decrypt", "parse"],
    reporter: ProgressReporter,
    *,
    process: Callable[[StagedAttachment], Awaitable[T]],
    record_failure: Callable[[StagedAttachment, str], Awaitable[None]],
    accept: Callable[[T], None],
    errors: list[str],
) -> int:
    items = [(row, f"{row.bank_code}/{row.original_filename}") for row in attachments]
    failed = 0
    for processed, (row, label) in enumerate(items, start=1):
        refreshed = False
        try:
            if inspect(row).expired:
                await session.refresh(row)
            refreshed = True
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
            if refreshed:
                try:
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
