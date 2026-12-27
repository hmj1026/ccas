"""分類規則載入與記憶體表示。

從 categories 資料表載入關鍵字-分類映射，
提供 RuleSet 作為分類引擎查詢的唯一來源。
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import Category

_WHITESPACE_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """正規化商家名稱或關鍵字。

    處理：
    1. 去除前後空白
    2. 壓縮連續空白為單一空格
    3. 轉為 ASCII 小寫（case-insensitive 比對）
    """
    return _WHITESPACE_RE.sub(" ", text.strip()).lower()


@dataclass(frozen=True)
class ClassificationRule:
    """單一分類規則（不可變）。

    Attributes:
        rule_id: categories 表的主鍵。
        keyword: 比對用關鍵字（原始值）。
        category: 對應的分類名稱。
        normalized_keyword: 建構時預先正規化的關鍵字（避免每次比對重跑 regex）。
    """

    rule_id: int
    keyword: str
    category: str
    normalized_keyword: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "normalized_keyword", normalize(self.keyword))


@dataclass(frozen=True)
class RuleSet:
    """規則集合（不可變）。

    載入後即為 snapshot，不會自動反映資料表的後續變更。
    需要更新時呼叫 load_rules() 取得新的 RuleSet。
    """

    rules: tuple[ClassificationRule, ...]

    @property
    def count(self) -> int:
        return len(self.rules)


async def load_rules(session: AsyncSession) -> RuleSet:
    """從 categories 資料表載入所有分類規則。

    Args:
        session: 非同步 DB Session。

    Returns:
        包含所有規則的 RuleSet 快照。
    """
    stmt = select(Category).order_by(Category.id)
    result = await session.execute(stmt)
    rows: Sequence[Category] = result.scalars().all()

    rules = tuple(
        ClassificationRule(
            rule_id=row.id,
            keyword=row.keyword,
            category=row.category,
        )
        for row in rows
    )
    return RuleSet(rules=rules)
