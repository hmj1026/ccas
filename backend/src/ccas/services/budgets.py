"""Budgets Agent query services."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.budget_assessment import BudgetAssessmentResult, assess_budgets
from ccas.services.identity import contains_sensitive_data
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.services.schemas import (
    BudgetAssessment,
    BudgetCurrentPeriod,
    BudgetStatus,
    BudgetStatusInput,
    BudgetStatusResult,
    Money,
    ServiceProjection,
)
from ccas.storage.agent_queries import list_budgets_query
from ccas.storage.models import Budget, BudgetScope


@dataclass(frozen=True)
class BudgetRead:
    """Native budget fields and the optional current-period assessment."""

    id: int
    scope: BudgetScope | str
    scope_ref: str | None
    amount_ntd: int
    alert_threshold_percent: int
    enabled: bool
    created_at: datetime
    updated_at: datetime
    current_period: BudgetAssessmentResult | None

    @classmethod
    def from_budget(
        cls, budget: Budget, current_period: BudgetAssessmentResult | None = None
    ) -> BudgetRead:
        return cls(
            id=budget.id,
            scope=budget.scope,
            scope_ref=budget.scope_ref,
            amount_ntd=budget.amount_ntd,
            alert_threshold_percent=budget.alert_threshold_percent,
            enabled=budget.enabled,
            created_at=budget.created_at,
            updated_at=budget.updated_at,
            current_period=current_period,
        )


@dataclass(kw_only=True)
class BudgetProjection(ServiceProjection[BudgetStatusResult]):
    rest_items: tuple[BudgetRead, ...]


async def budget_status(
    session: AsyncSession,
    *,
    scope: (
        Literal["monthly_total", "monthly_category", "monthly_bank"] | str | None
    ) = None,
    include_current_period: bool = False,
    month: str | None = None,
) -> BudgetProjection:
    """Fetch budget statuses with optional current period spending aggregation."""
    try:
        input_dto = BudgetStatusInput(
            scope=scope,  # type: ignore[arg-type]
            include_current_period=include_current_period,
            month=month,
        )
    except ValidationError as exc:
        raise AgentQueryError(QueryErrorKind.INVALID_ARGUMENT) from exc

    scope_filter = input_dto.scope
    budgets = await list_budgets_query(session, scope=scope_filter)

    today = date.today()
    period = f"{today.year:04d}-{today.month:02d}"

    current_map: dict[int, BudgetAssessmentResult] = {}
    if input_dto.include_current_period:
        current_map = await assess_budgets(session, budgets, period)
    assessment_map = (
        await assess_budgets(session, budgets, input_dto.month)
        if input_dto.month is not None
        else {}
    )

    items: list[BudgetStatus] = []
    rest_items: list[BudgetRead] = []

    for b in budgets:
        if b.scope_ref and contains_sensitive_data(b.scope_ref):
            raise AgentQueryError(QueryErrorKind.SENSITIVE_BUDGET_DATA)

        current_dto: BudgetCurrentPeriod | None = None
        if input_dto.include_current_period:
            current = current_map[b.id]
            current_dto = BudgetCurrentPeriod(
                period_year_month=period,
                amount=Money(currency="TWD", value=str(int(b.amount_ntd))),
                current_amount=Money(
                    currency="TWD", value=str(current.spent_amount_ntd)
                ),
                percent=current.percent,
                threshold_breached=current.threshold_breached,
                alert_threshold_percent=b.alert_threshold_percent,
            )

        scope_val = b.scope.value if isinstance(b.scope, BudgetScope) else str(b.scope)

        try:
            assessment = None
            if input_dto.month is not None:
                evaluated = assessment_map[b.id]
                assessment = BudgetAssessment(
                    period_year_month=input_dto.month,
                    budget_basis="current_settings",
                    amount=Money(currency="TWD", value=str(int(b.amount_ntd))),
                    spent_amount=Money(
                        currency="TWD", value=str(evaluated.spent_amount_ntd)
                    ),
                    percent=evaluated.percent,
                    threshold_breached=evaluated.threshold_breached,
                    alert_threshold_percent=b.alert_threshold_percent,
                )
            status_item = BudgetStatus(
                id=b.id,
                scope=scope_val,  # type: ignore[arg-type]
                scope_ref=b.scope_ref,
                amount=Money(currency="TWD", value=str(int(b.amount_ntd))),
                alert_threshold_percent=b.alert_threshold_percent,
                enabled=b.enabled,
                current_period=current_dto,
                assessment=assessment,
            )
        except ValidationError as exc:
            raise AgentQueryError(QueryErrorKind.MALFORMED_BUDGET_DATA) from exc

        items.append(status_item)
        rest_items.append(BudgetRead.from_budget(b, current_map.get(b.id)))

    return BudgetProjection(
        payload=BudgetStatusResult(data=items),
        rest_items=tuple(rest_items),
    )
