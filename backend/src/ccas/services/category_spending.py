"""消費類別統計：依帳單月份彙總各消費類別的交易淨額。

網頁分析（類別分布、月對月比較）與 Telegram ``/category`` 共用這裡的規則：

- 歸期依信用卡帳單的帳單月份（``Bill.billing_month``），不看交易日期。
- 未分類（``category`` 為 NULL）的交易歸入預設消費類別。
- 金額為交易淨額：退款以負數與同類別消費相抵；已辨識的前期帳單繳款列不納入彙總。

銀行應繳總額（``Bill.total_amount``）是另一個指標，不在此模組。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.constants import DEFAULT_CATEGORY
from ccas.shared.payment_rows import exclude_payment_rows_condition
from ccas.storage.models import Bill, Transaction

_CATEGORY = func.coalesce(Transaction.category, DEFAULT_CATEGORY)
_NET_AMOUNT = func.coalesce(func.sum(Transaction.amount), 0)


def rank(totals: Mapping[str, int]) -> list[tuple[str, int]]:
    """依金額降冪排序；金額相同時依類別名稱，確保輸出穩定。"""
    return sorted(totals.items(), key=lambda item: (-item[1], item[0]))


def _base() -> Select[tuple[str, int]]:
    return (
        select(_CATEGORY, _NET_AMOUNT)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
    )


async def category_totals(
    session: AsyncSession,
    *,
    month: str | None = None,
    year: int | None = None,
) -> list[tuple[str, int]]:
    """指定帳單月份（優先）、年度或全期間的類別淨額，依金額降冪。"""
    stmt = _base().group_by(_CATEGORY)
    if month is not None:
        stmt = stmt.where(Bill.billing_month == month)
    elif year is not None:
        stmt = stmt.where(Bill.billing_month.startswith(f"{year}-"))
    rows = (await session.execute(stmt)).tuples().all()
    return rank({category: int(total) for category, total in rows})


async def category_totals_by_month(
    session: AsyncSession, months: Sequence[str]
) -> dict[str, dict[str, int]]:
    """一次查詢多個帳單月份，回傳 ``{billing_month: {category: total}}``。

    沒有交易的月份不出現在結果中。
    """
    stmt = (
        select(Bill.billing_month, _CATEGORY, _NET_AMOUNT)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(Bill.billing_month.in_(list(months)))
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
        .group_by(Bill.billing_month, _CATEGORY)
    )
    result: dict[str, dict[str, int]] = {}
    for billing_month, category, total in (await session.execute(stmt)).tuples():
        result.setdefault(billing_month, {})[category] = int(total)
    return result
