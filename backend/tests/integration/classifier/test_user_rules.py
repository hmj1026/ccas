"""UserRuleMatcher 整合測試（DB 載入、同步比對契約與 load 期 ReDoS burn-in）。

純記憶體 pattern_type / 排序單元測試由
``tests/unit/classifier/test_user_rules.py`` 覆蓋。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time

from sqlalchemy.ext.asyncio import AsyncSession

from ccas.classifier import user_rules
from ccas.classifier.user_rules import UserRule, UserRuleMatcher
from ccas.storage.models import Category, PatternType, UserClassificationRule


async def test_sync_matching_without_executor(monkeypatch) -> None:
    """內部比對維持同步不經 executor，對外 ``match()`` 維持 async 契約。"""
    assert not inspect.iscoroutinefunction(UserRuleMatcher._matches)
    assert not inspect.iscoroutinefunction(UserRuleMatcher._regex_match)
    assert inspect.iscoroutinefunction(UserRuleMatcher.match)

    def _boom(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("run_in_executor must not be called per-transaction")

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", _boom)

    matcher = UserRuleMatcher(
        [
            UserRule(
                id=1,
                pattern=r"^7-?eleven",
                pattern_type=PatternType.REGEX,
                category_name="便利商店",
                priority=0,
            )
        ]
    )
    assert await matcher.match("7-Eleven") == "便利商店"


class TestLoadFromDb:
    async def test_load_empty_excludes_disabled_and_orders_by_priority_desc(
        self, db_session: AsyncSession
    ) -> None:
        """空表回 0 筆；載入時排除 disabled 並依 priority DESC 排序。"""
        empty = await UserRuleMatcher.load(db_session)
        assert empty.count == 0
        assert await empty.match("anything") is None

        food = Category(keyword="星巴克", category="餐飲")
        shop = Category(keyword="購物", category="購物")
        gas = Category(keyword="加油", category="交通")
        db_session.add_all([food, shop, gas])
        await db_session.flush()

        db_session.add_all(
            [
                UserClassificationRule(
                    pattern="台灣",
                    pattern_type=PatternType.KEYWORD,
                    category_id=food.id,
                    priority=5,
                    enabled=True,
                ),
                UserClassificationRule(
                    pattern="台灣",
                    pattern_type=PatternType.KEYWORD,
                    category_id=shop.id,
                    priority=10,
                    enabled=True,
                ),
                UserClassificationRule(
                    pattern="^7-?eleven",
                    pattern_type=PatternType.REGEX,
                    category_id=food.id,
                    priority=20,
                    enabled=True,
                ),
                # disabled rule — load() 應排除
                UserClassificationRule(
                    pattern="加油站",
                    pattern_type=PatternType.KEYWORD,
                    category_id=gas.id,
                    priority=5,
                    enabled=False,
                ),
            ]
        )
        await db_session.flush()

        matcher = await UserRuleMatcher.load(db_session)
        assert matcher.count == 3
        assert await matcher.match("7-Eleven") == "餐飲"
        assert await matcher.match("台灣大哥大") == "購物"
        assert await matcher.match("中油加油站") is None


class TestLoadTimeBurnIn:
    """ReDoS 防護移至 load 期：catastrophic regex 於載入時 burn-in 失敗即停用。"""

    async def _seed(self, session: AsyncSession, regex_pattern: str) -> None:
        risk = Category(keyword="r", category="風險")
        safe = Category(keyword="s", category="安全")
        session.add_all([risk, safe])
        await session.flush()
        session.add_all(
            [
                UserClassificationRule(
                    pattern=regex_pattern,
                    pattern_type=PatternType.REGEX,
                    category_id=risk.id,
                    priority=20,
                    enabled=True,
                ),
                UserClassificationRule(
                    pattern="安全商店",
                    pattern_type=PatternType.KEYWORD,
                    category_id=safe.id,
                    priority=10,
                    enabled=True,
                ),
            ]
        )
        await session.flush()

    async def test_safe_regex_survives_and_catastrophic_disabled_at_load(
        self, db_session: AsyncSession, monkeypatch, caplog
    ) -> None:
        await self._seed(db_session, r"^7-?eleven")
        safe_matcher = await UserRuleMatcher.load(db_session)
        assert safe_matcher.count == 2
        assert await safe_matcher.match("7eleven 門市") == "風險"

        def slow_search(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
            time.sleep(0.5)
            return None

        monkeypatch.setattr(user_rules, "_re_search", slow_search)
        monkeypatch.setattr(user_rules, "REGEX_BURN_IN_TIMEOUT_SECONDS", 0.05)

        with caplog.at_level("WARNING", logger="ccas.classifier.user_rules"):
            matcher = await UserRuleMatcher.load(db_session)

        assert matcher.count == 1
        assert await matcher.match("安全商店分店") == "安全"
        assert any("burn-in" in r.message.lower() for r in caplog.records)

    async def test_alternation_bomb_caught_by_mixed_char_probes(
        self, db_session: AsyncSession, monkeypatch, caplog
    ) -> None:
        """ambiguous alternation（``(a|b|ab)+``）須靠混合字元探測偵測回溯爆炸。"""

        def selective_slow(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
            if "ab" in text:
                time.sleep(0.5)
            return None

        monkeypatch.setattr(user_rules, "_re_search", selective_slow)
        monkeypatch.setattr(user_rules, "REGEX_BURN_IN_TIMEOUT_SECONDS", 0.05)

        await self._seed(db_session, r"(a|b|ab)+$")

        with caplog.at_level("WARNING", logger="ccas.classifier.user_rules"):
            matcher = await UserRuleMatcher.load(db_session)

        assert matcher.count == 1
        assert await matcher.match("安全商店分店") == "安全"
        assert any("burn-in" in r.message.lower() for r in caplog.records)
