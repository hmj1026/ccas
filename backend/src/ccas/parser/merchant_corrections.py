"""商家名稱更正在解析寫入時的套用（ADR-0006）。

``parser.staging`` 每張帳單載入一次該銀行的更正，逐筆交易以解析商家文字完全
相等比對。商家名稱無法辨識的佔位文字不是解析商家文字，永遠不改寫。

放在 ``parser`` 而非 ``shared``：佔位文字定義於 ``parser.transaction_rows``，
``shared`` 不向上依賴 parser；也不能放在 ``services``，因為 ``services`` 已依賴
``parser.result``，``parser.staging`` 反向 import 會形成套件循環。
"""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser.transaction_rows import UNREADABLE_MERCHANT_PLACEHOLDER
from ccas.storage.models import MerchantCorrection


async def load_corrections(session: AsyncSession, bank_code: str) -> Mapping[str, str]:
    """回傳該銀行的 ``{解析商家文字: 更正後的商家名稱}``。"""
    rows = await session.execute(
        select(MerchantCorrection.parsed_text, MerchantCorrection.corrected_text).where(
            MerchantCorrection.bank_code == bank_code
        )
    )
    return {parsed_text: corrected_text for parsed_text, corrected_text in rows.all()}


def correct_merchant(
    corrections: Mapping[str, str], parsed_text: str
) -> tuple[str, str | None]:
    """回傳 ``(merchant, parsed_merchant)``。

    沒有符合的更正或文字為佔位文字時回傳 ``(parsed_text, None)``；符合時回傳
    ``(更正後的商家名稱, parsed_text)``。
    """
    if parsed_text == UNREADABLE_MERCHANT_PLACEHOLDER:
        return parsed_text, None
    corrected = corrections.get(parsed_text)
    if corrected is None:
        return parsed_text, None
    return corrected, parsed_text
