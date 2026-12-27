"""Budget evaluator (bills-management-and-insights §6.6-§6.10).

每日由 scheduler 觸發 ``evaluate_budgets``：

1. 遍歷 ``budgets`` 表所有 enabled rows
2. 對每個 budget，依 scope 累計當月花費（與 router ``current-period`` 相同邏輯）
3. 若百分比 ≥ ``alert_threshold_percent`` 且更高 threshold 尚未觸發，
   寫入 ``budget_alerts`` row + 加入待推訊息 buffer
4. 觸發 100% 也視為更高 threshold（即 80% 已通知後再越 100% 仍會推一次）
5. Telegram 訊息聚合：所有當次新增 alerts 合併為單則訊息，經 ``ccas.outbox`` 投遞

去重邏輯：以 ``(budget_id, period_year_month, threshold_breached_percent)``
查詢 ``budget_alerts``；存在則跳過。實際 threshold ladder 為
``[alert_threshold_percent, 100]``（兩階段）。

Telegram 未設定 / 推送失敗：log warning，不 raise；alerts 仍寫入 DB
（保留 banner / 後續手動補推可能性）。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.budget_assessment import assess_budgets
from ccas.config import get_settings
from ccas.outbox import BudgetAlertsClaim, DeliveryStatus, Outbox
from ccas.storage.models import (
    Budget,
    BudgetAlert,
    BudgetScope,
)

logger = logging.getLogger(__name__)


def _current_year_month(today: date | None = None) -> str:
    today = today or date.today()
    return f"{today.year:04d}-{today.month:02d}"


def _scope_label(b: Budget) -> str:
    if b.scope == BudgetScope.MONTHLY_TOTAL:
        return "整月支出"
    if b.scope == BudgetScope.MONTHLY_CATEGORY:
        return f"類別「{b.scope_ref}」"
    if b.scope == BudgetScope.MONTHLY_BANK:
        return f"銀行「{b.scope_ref}」"
    return str(b.scope)


def _format_aggregated_message(
    period: str, alerts: list[tuple[Budget, BudgetAlert]]
) -> str:
    """聚合多筆 alert 為單則 Telegram 訊息。"""
    lines = [f"預算超支警示（{period}）", ""]
    for budget, alert in alerts:
        pct = alert.threshold_breached_percent
        cur = alert.current_amount_ntd
        amt = budget.amount_ntd
        lines.append(f"- {_scope_label(budget)}：${cur:,} / ${amt:,}（{pct}% 已達）")
    return "\n".join(lines)


async def _existing_alerts_map(
    session: AsyncSession, budget_ids: list[int], period_ym: str
) -> dict[tuple[int, int], BudgetAlert]:
    """一次查出多個 budget 在當期既有的 alert rows，避免迴圈內 N+1。

    回傳 ``{(budget_id, threshold_breached_percent): BudgetAlert}``。同時涵蓋
    notified=True（已完成）與 notified=False（已建立但推播未成功，待補推）兩
    種狀態，由呼叫端依 ``notified`` 判定是否略過或重用。
    """
    result: dict[tuple[int, int], BudgetAlert] = {}
    if not budget_ids:
        return result
    stmt = select(BudgetAlert).where(
        BudgetAlert.budget_id.in_(budget_ids),
        BudgetAlert.period_year_month == period_ym,
    )
    for alert in (await session.execute(stmt)).scalars().all():
        result[(alert.budget_id, alert.threshold_breached_percent)] = alert
    return result


async def evaluate_budgets(
    session: AsyncSession,
    *,
    today: date | None = None,
    outbox: Outbox | None = None,
) -> dict[str, int]:
    """Evaluate all enabled budgets for the current period.

    Alert rows are committed first (``notified=False``); delivery then goes
    through :class:`ccas.outbox.Outbox` with :class:`BudgetAlertsClaim`, which
    marks them ``notified=True`` only after a successful send.

    Args:
        outbox: notification delivery (injected by tests); ``None`` builds one
            from settings.

    Returns:
        ``{"alerts_triggered": N, "skipped": M}``
    """
    period = _current_year_month(today)
    enabled_stmt = select(Budget).where(Budget.enabled.is_(True))
    budgets = (await session.execute(enabled_stmt)).scalars().all()

    triggered: list[tuple[Budget, BudgetAlert]] = []
    skipped = 0

    # 一次撈出所有 enabled budget 在當期的既有 alert thresholds + 當月累計花費，
    # 兩者皆批次查詢（R28 + R-budget-N+1：消除迴圈內 N+1）。
    active_budgets = [b for b in budgets if b.amount_ntd > 0]
    active_ids = [b.id for b in active_budgets]
    existing_map = await _existing_alerts_map(session, active_ids, period)
    assessments = await assess_budgets(session, active_budgets, period)

    for budget in budgets:
        if budget.amount_ntd <= 0:
            skipped += 1
            continue

        assessment = assessments[budget.id]
        current = assessment.spent_amount_ntd

        # Two-tier ladder: configured threshold + 100% (over-budget)
        thresholds: list[int] = sorted({budget.alert_threshold_percent, 100})
        for tier in thresholds:
            existing_alert = existing_map.get((budget.id, tier))
            # 已確認投遞與結果未確認的告警均略過。
            if existing_alert is not None and (
                existing_alert.notified
                or existing_alert.delivery_claimed_at is not None
            ):
                continue
            if not assessment.reaches(tier):
                continue
            if existing_alert is not None:
                # 補推：重用既有未通知 row，刷新累計金額。
                existing_alert.current_amount_ntd = current
                triggered.append((budget, existing_alert))
            else:
                alert = BudgetAlert(
                    budget_id=budget.id,
                    period_year_month=period,
                    threshold_breached_percent=tier,
                    current_amount_ntd=current,
                    triggered_at=datetime.now(UTC),
                    notified=False,
                )
                try:
                    async with session.begin_nested():
                        session.add(alert)
                        await session.flush()
                except IntegrityError:
                    # Concurrent evaluator won the unique-index race for this
                    # (budget_id, period, tier); skip so the batch continues.
                    logger.info(
                        "Concurrent budget alert already exists for budget_id=%d "
                        "period=%s tier=%d; skipping duplicate",
                        budget.id,
                        period,
                        tier,
                    )
                    continue
                triggered.append((budget, alert))

    if not triggered:
        return {"alerts_triggered": 0, "skipped": skipped}

    # 先 commit alert rows（notified 仍為 False）以保證持久化，再嘗試推播。
    await session.commit()

    if outbox is None:
        outbox = Outbox.from_settings(get_settings(), session)
    alerts = [alert for _budget, alert in triggered]
    claim = BudgetAlertsClaim(alerts)
    by_id = {alert.id: (budget, alert) for budget, alert in triggered}
    outcome = await outbox.deliver(
        claim,
        lambda: _format_aggregated_message(
            period, [by_id[i] for i in claim.claimed_ids]
        ),
    )
    match outcome.status:
        case DeliveryStatus.SENT:
            logger.info("Sent aggregated budget alert message (%d alerts)", len(alerts))
        case DeliveryStatus.SKIPPED_UNCONFIGURED:
            logger.info(
                "Telegram disabled; %d budget alert(s) recorded without push",
                len(alerts),
            )
        case DeliveryStatus.FAILED | DeliveryStatus.UNCONFIRMED:
            # notified 留 False，alert rows 已持久化，下次重跑會補推。
            logger.warning("Failed to send budget alert message: %s", outcome.error)
        case DeliveryStatus.ALREADY_DELIVERED:
            pass  # triggered 皆為 notified=False，不會發生。

    return {"alerts_triggered": len(triggered), "skipped": skipped}
