"""Carry a bill's manual edits across a forced re-parse (#278).

A forced re-parse deletes the bill and its transactions and creates them
again, so the new rows have new ids. Before the delete, ``snapshot_bill``
records every transaction of the old bill; after the rebuild,
``restore_edits`` writes each manual edit (manual category override, note,
tags, merchant alias) onto the new transaction that is the same statement row.

Two rows are the same statement row when they share the transaction date and
the amount. The merchant text is not part of that identity, because a forced
re-parse is how a better merchant reading replaces a worse one. Among rows
with the same date and amount:

1. rows whose parsed merchant text is identical pair up, in statement order;
2. the rows left over pair up in statement order only when both sides have the
   same number left; otherwise their edits are dropped and counted, because a
   guess would put a note on the wrong purchase.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import Transaction


@dataclass(frozen=True)
class ManualEdits:
    """What the user changed on one transaction."""

    category_override: str | None
    """The category of a manual category override; None when there is none."""
    note: str | None
    tags: tuple[str, ...]
    merchant_alias: str


@dataclass(frozen=True)
class SnapshotRow:
    """One transaction of the bill about to be deleted, in statement order."""

    trans_date: date
    amount: int
    parsed_text: str
    edits: ManualEdits | None
    """None when the user changed nothing on this transaction."""


@dataclass(frozen=True)
class RestoreReport:
    """How many edited transactions there were and how many lost their edits."""

    edited: int
    dropped: int


def _parsed_text(txn: Transaction) -> str:
    return txn.parsed_merchant if txn.parsed_merchant is not None else txn.merchant


def _edits_of(txn: Transaction) -> ManualEdits | None:
    tags = tuple(txn.tags or ())
    if not (txn.manual_category_override or txn.note or tags or txn.merchant_alias):
        return None
    return ManualEdits(
        category_override=txn.category if txn.manual_category_override else None,
        note=txn.note,
        tags=tags,
        merchant_alias=txn.merchant_alias,
    )


async def _bill_transactions(
    session: AsyncSession, bill_id: int
) -> Sequence[Transaction]:
    rows = await session.execute(
        select(Transaction)
        .where(Transaction.bill_id == bill_id)
        .order_by(Transaction.id)
    )
    return rows.scalars().all()


async def snapshot_bill(session: AsyncSession, bill_id: int) -> list[SnapshotRow]:
    """Record every transaction of a bill, edited or not, in statement order.

    Unedited rows are kept too: they take part in the pairing, so an edit is
    not handed to a neighbour with the same date and amount.
    """
    return [
        SnapshotRow(
            trans_date=txn.trans_date,
            amount=txn.amount,
            parsed_text=_parsed_text(txn),
            edits=_edits_of(txn),
        )
        for txn in await _bill_transactions(session, bill_id)
    ]


def _apply(edits: ManualEdits, txn: Transaction) -> None:
    if edits.category_override is not None:
        txn.category = edits.category_override
        txn.manual_category_override = True
    txn.note = edits.note
    txn.tags = list(edits.tags)
    txn.merchant_alias = edits.merchant_alias


def _pair(
    old_rows: list[SnapshotRow], new_rows: list[Transaction]
) -> list[tuple[SnapshotRow, Transaction | None]]:
    """Pair rows that share a date and an amount; None means no safe match."""
    unused = list(new_rows)
    paired: dict[int, Transaction] = {}
    for index, old in enumerate(old_rows):
        match = next((n for n in unused if _parsed_text(n) == old.parsed_text), None)
        if match is not None:
            paired[index] = match
            unused.remove(match)
    left = [index for index in range(len(old_rows)) if index not in paired]
    if len(left) == len(unused):
        paired.update(zip(left, unused, strict=True))
    return [(old, paired.get(index)) for index, old in enumerate(old_rows)]


async def restore_edits(
    session: AsyncSession, snapshot: Sequence[SnapshotRow], bill_id: int
) -> RestoreReport:
    """Write the snapshot's manual edits onto the rebuilt bill's transactions."""
    edited = sum(1 for row in snapshot if row.edits is not None)
    if edited == 0:
        return RestoreReport(edited=0, dropped=0)

    old_groups: dict[tuple[date, int], list[SnapshotRow]] = defaultdict(list)
    for row in snapshot:
        old_groups[(row.trans_date, row.amount)].append(row)
    new_groups: dict[tuple[date, int], list[Transaction]] = defaultdict(list)
    for txn in await _bill_transactions(session, bill_id):
        new_groups[(txn.trans_date, txn.amount)].append(txn)

    dropped = 0
    for key, old_rows in old_groups.items():
        for old, new in _pair(old_rows, new_groups.get(key, [])):
            if old.edits is None:
                continue
            if new is None:
                dropped += 1
            else:
                _apply(old.edits, new)
    await session.flush()
    return RestoreReport(edited=edited, dropped=dropped)
