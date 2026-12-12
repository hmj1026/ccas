"""把商家名稱更正同步到既有消費交易（ADR-0006）。

建立、修改、刪除更正共用 :func:`sync_transactions`。比對一律用
``COALESCE(parsed_merchant, merchant)``（解析商家文字），所以更正不會接續。
函式只 flush 不 commit，讓呼叫端把更正本身與交易改寫放進同一個資料庫交易。
解析時的套用見 ``ccas.parser.merchant_corrections``。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.classifier.decision import Classifier
from ccas.shared.payment_rows import classify_transaction
from ccas.storage.models import Bill, Transaction


@dataclass(frozen=True)
class SyncCounts:
    """同步結果：改寫的交易筆數，以及其中保留手動分類覆寫的筆數。"""

    updated_count: int
    manual_category_kept_count: int


def parsed_text_of_transaction() -> ColumnElement[str]:
    """交易的解析商家文字：沒有套用更正時就是 ``merchant``。"""
    return func.coalesce(Transaction.parsed_merchant, Transaction.merchant)


async def sync_transactions(
    session: AsyncSession,
    *,
    bank_code: str,
    parsed_text: str,
    corrected_text: str | None,
) -> SyncCounts:
    """把該銀行解析商家文字為 ``parsed_text`` 的交易改為 ``corrected_text``。

    ``corrected_text`` 為 ``None`` 時（刪除更正）還原為解析商家文字並清除
    ``parsed_merchant``。每筆交易依新商家名稱重新判定交易性質與消費類別；
    手動分類覆寫的交易保留既有消費類別。不碰商家別名，不 commit。
    """
    rows = (
        (
            await session.execute(
                select(Transaction)
                .join(Bill, Transaction.bill_id == Bill.id)
                .where(
                    Bill.bank_code == bank_code,
                    parsed_text_of_transaction() == parsed_text,
                )
                .order_by(Transaction.id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return SyncCounts(updated_count=0, manual_category_kept_count=0)

    classifier = await Classifier.load(session)
    kept = 0
    for txn in rows:
        if corrected_text is None:
            txn.merchant = parsed_text
            txn.parsed_merchant = None
        else:
            txn.merchant = corrected_text
            txn.parsed_merchant = parsed_text
        txn.kind = classify_transaction(bank_code, txn.merchant, txn.amount)
        decision = await classifier.decide(txn)
        if decision.category is None:
            kept += 1
        else:
            txn.category = decision.category
    await session.flush()
    return SyncCounts(updated_count=len(rows), manual_category_kept_count=kept)
