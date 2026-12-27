"""Pure contract tests for the Agent service DTOs and query inputs."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from ccas.config import Settings
from ccas.services.query_errors import (
    AgentQueryError,
    QueryErrorKind,
    public_query_error,
)
from ccas.services.schemas import (
    BudgetStatusInput,
    EmptyInput,
    GetBillInput,
    ListBillsInput,
    Money,
    QueryTransactionsInput,
)

AGENT_INPUT_MODELS = (
    ListBillsInput,
    GetBillInput,
    QueryTransactionsInput,
    EmptyInput,
    BudgetStatusInput,
)


def test_public_error_bill_identity_safe_and_sanitized() -> None:
    payload = public_query_error(AgentQueryError(QueryErrorKind.BILL_NOT_FOUND, id=42))
    assert payload == {"code": "resource_not_found", "message": "Bill #42 not found."}

    for identity in ("4111111111111111", "999999999999999999999999999999"):
        sanitized = public_query_error(
            AgentQueryError(QueryErrorKind.BILL_NOT_FOUND, id=identity)
        )
        assert set(sanitized) == {"code", "message"}, f"identity={identity!r}"
        assert sanitized["code"] == "resource_not_found"
        assert identity not in sanitized["message"], f"leaked {identity!r}"
        assert sanitized["message"].strip()


def test_agent_input_defaults_and_explicit_budget_month() -> None:
    bills = ListBillsInput()
    transactions = QueryTransactionsInput()
    budget = BudgetStatusInput()

    assert bills.status == "all"
    assert bills.page == 1
    assert bills.page_size == 20
    assert transactions.sort == "trans_date_desc"
    assert transactions.page == 1
    assert transactions.page_size == 20
    assert budget.scope is None
    assert budget.include_current_period is False
    assert EmptyInput().model_dump() == {}
    assert BudgetStatusInput(month="2026-03").model_dump()["month"] == "2026-03"


def test_agent_inputs_forbid_extra_properties() -> None:
    for model in AGENT_INPUT_MODELS:
        assert model.model_json_schema()["additionalProperties"] is False, (
            model.__name__
        )

    extra_cases: tuple[tuple[type[Any], dict[str, Any]], ...] = (
        (ListBillsInput, {"unexpected": "value"}),
        (GetBillInput, {"bill_id": 1, "unexpected": "value"}),
        (QueryTransactionsInput, {"unexpected": "value"}),
        (EmptyInput, {"unexpected": "value"}),
        (BudgetStatusInput, {"unexpected": "value"}),
    )
    for model, kwargs in extra_cases:
        with pytest.raises(ValidationError):
            model(**kwargs)


def test_agent_inputs_reject_invalid_bounds_and_formats() -> None:
    cases: tuple[tuple[type[Any], dict[str, Any]], ...] = (
        (GetBillInput, {"bill_id": 0}),
        (ListBillsInput, {"year": 1999}),
        (ListBillsInput, {"year": 2100}),
        (ListBillsInput, {"page": 0}),
        (ListBillsInput, {"page_size": 0}),
        (ListBillsInput, {"page_size": 101}),
        (ListBillsInput, {"month": "2026-13"}),
        (ListBillsInput, {"month": "2026-1"}),
        (QueryTransactionsInput, {"month": "March"}),
        (QueryTransactionsInput, {"q": "x"}),
        (QueryTransactionsInput, {"sort": "date_desc"}),
        (BudgetStatusInput, {"scope": "weekly"}),
    )
    for model, kwargs in cases:
        with pytest.raises(ValidationError):
            model(**kwargs)


def test_agent_inputs_use_strict_integer_and_boolean_types() -> None:
    cases: tuple[tuple[type[Any], dict[str, Any]], ...] = (
        (ListBillsInput, {"year": True}),
        (ListBillsInput, {"page": "1"}),
        (GetBillInput, {"bill_id": "1"}),
        (QueryTransactionsInput, {"page_size": False}),
        (BudgetStatusInput, {"include_current_period": 1}),
    )
    for model, kwargs in cases:
        with pytest.raises(ValidationError):
            model(**kwargs)


def test_money_valid_and_invalid_values() -> None:
    for value in ("-1234", "0", "12.50"):
        money = Money(currency="TWD", value=value)
        assert money.currency == "TWD"
        assert money.value == value
        assert money.model_dump(mode="json") == {"currency": "TWD", "value": value}

    invalid_cases: tuple[dict[str, Any], ...] = (
        {"currency": "USD", "value": "10"},
        {"currency": "TWD", "value": "1e3"},
        {"currency": "TWD", "value": "NaN"},
        {"currency": "TWD", "value": 1.5},
    )
    for kwargs in invalid_cases:
        with pytest.raises(ValidationError):
            Money(**kwargs)


def test_settings_agent_write_enabled_env_default_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.delenv("AGENT_WRITE_ENABLED", raising=False)
    assert Settings(_env_file=None).agent_write_enabled is False

    monkeypatch.setenv("AGENT_WRITE_ENABLED", "true")
    assert Settings(_env_file=None).agent_write_enabled is True
