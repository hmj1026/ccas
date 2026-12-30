"""Agent 查詢錯誤種類與公開投影。

每個錯誤種類的對外文字在此釘住：外部 Agent 看到的字串變動必須是刻意的。
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from ccas.services.query_errors import (
    AgentQueryError,
    QueryErrorKind,
    public_query_error,
    public_unexpected_error,
)

K = QueryErrorKind

PINNED: dict[QueryErrorKind, tuple[str, str]] = {
    K.RESOURCE_NOT_FOUND: (
        "resource_not_found",
        "The requested resource was not found.",
    ),
    K.NO_PIPELINE_RUNS: (
        "resource_not_found",
        "No pipeline runs found.",
    ),
    K.INVALID_ARGUMENT: (
        "invalid_argument",
        "Invalid argument provided.",
    ),
    K.PIPELINE_CONFIRMATION_REQUIRED: (
        "invalid_argument",
        "Explicit caller confirmation (confirm=true) is required "
        "to trigger a bank pipeline.",
    ),
    K.INVALID_STAGE_RANGE: (
        "invalid_argument",
        "Invalid pipeline stage range: from_stage must not follow to_stage.",
    ),
    K.PIPELINE_ALREADY_RUNNING: (
        "invalid_argument",
        "A pipeline run is already in progress; retry after it finishes.",
    ),
    K.INVESTMENT_STATEMENT_TEXT_NOT_AVAILABLE: (
        "resource_not_found",
        "No text is stored for this investment statement.",
    ),
    K.INVESTMENT_CONFIRMATION_REQUIRED: (
        "invalid_argument",
        "Explicit caller confirmation (confirm=true) is required "
        "to retry an investment statement.",
    ),
    K.INVESTMENTS_DISABLED: (
        "invalid_argument",
        "Broker statement collection is disabled.",
    ),
    K.INVESTMENT_SOURCE_UNAVAILABLE: (
        "invalid_argument",
        "Broker source is not configured or not enabled.",
    ),
    K.INVESTMENT_RUN_ALREADY_RUNNING: (
        "invalid_argument",
        "A broker collection run is already in progress; retry after it finishes.",
    ),
    K.INVALID_BROKERS_CONFIG: (
        "needs_human",
        "Broker configuration is invalid; human review required.",
    ),
    K.REDACTION_SECRETS_UNAVAILABLE: (
        "needs_human",
        "Stored passwords could not be read, so statement data cannot be masked; "
        "human review required.",
    ),
    K.INVESTMENT_TEXT_DECRYPT_FAILED: (
        "needs_human",
        "Stored statement text could not be decrypted; human review required.",
    ),
    K.MALFORMED_BILLING_MONTH: (
        "needs_human",
        "Database contains malformed billing month; human review required.",
    ),
    K.MALFORMED_CARD_DATA: (
        "needs_human",
        "Database contains malformed card data; human review required.",
    ),
    K.MALFORMED_BILL_DATA: (
        "needs_human",
        "Database contains malformed bill data; human review required.",
    ),
    K.MALFORMED_BUDGET_DATA: (
        "needs_human",
        "Database contains malformed budget data; human review required.",
    ),
    K.MALFORMED_TRANSACTION_DATA: (
        "needs_human",
        "Database contains malformed transaction data; human review required.",
    ),
    K.MALFORMED_STAGE_SUMMARY: (
        "needs_human",
        "Database contains malformed stage summary data; human review required.",
    ),
    K.MALFORMED_PIPELINE_DATA: (
        "needs_human",
        "Database contains malformed pipeline data; human review required.",
    ),
    K.SENSITIVE_BILL_DATA: (
        "needs_human",
        "Bill data contains sensitive information requiring human review.",
    ),
    K.SENSITIVE_BUDGET_DATA: (
        "needs_human",
        "Budget data contains sensitive information requiring human review.",
    ),
    K.SENSITIVE_TRANSACTION: (
        "needs_human",
        "Transaction contains sensitive information requiring human review.",
    ),
    K.SENSITIVE_QUERY_RESULT: (
        "needs_human",
        "Query result contains sensitive information requiring human review.",
    ),
    K.SENSITIVE_PIPELINE_STAGE: (
        "needs_human",
        "Pipeline stage contains sensitive information requiring human review.",
    ),
    K.SENSITIVE_TRANSACTION_MERCHANT: (
        "needs_human",
        "Transaction merchant contains sensitive information.",
    ),
    K.SENSITIVE_PIPELINE_COUNT_KEY: (
        "needs_human",
        "Pipeline count key contains sensitive information.",
    ),
    K.SENSITIVE_PIPELINE_ID: (
        "needs_human",
        "Pipeline id contains sensitive information.",
    ),
    K.SENSITIVE_PIPELINE_JOB_ID: (
        "needs_human",
        "Pipeline job_id contains sensitive information.",
    ),
    K.SENSITIVE_PIPELINE_TRIGGERED_BY: (
        "needs_human",
        "Pipeline triggered_by contains sensitive information.",
    ),
    K.SENSITIVE_PIPELINE_CURRENT_STAGE: (
        "needs_human",
        "Pipeline current_stage contains sensitive information.",
    ),
    K.PIPELINE_COUNTS_INVALID: (
        "needs_human",
        "Pipeline counts must be nonnegative integers.",
    ),
    K.PIPELINE_NEEDS_HUMAN: (
        "needs_human",
        "Pipeline execution failed and requires human intervention.",
    ),
    K.PIPELINE_RETRIES_EXHAUSTED: (
        "needs_human",
        "Pipeline execution failed after retries were exhausted; "
        "manual review and check required.",
    ),
    K.INVALID_DATA: (
        "needs_human",
        "Database contains invalid data; human review required.",
    ),
    K.QUERY_FAILED: (
        "needs_human",
        "Agent query failed; manual review and check required.",
    ),
}

ID_KINDS = (
    K.BILL_NOT_FOUND,
    K.PIPELINE_RUN_NOT_FOUND,
    K.INVESTMENT_STATEMENT_NOT_FOUND,
)


def test_every_kind_is_pinned_and_renders_code_text_and_needs_human() -> None:
    assert set(PINNED) | set(ID_KINDS) == set(QueryErrorKind)

    for kind, (code, message) in PINNED.items():
        error = AgentQueryError(kind)
        assert (error.kind, error.code, error.message) == (
            kind,
            code,
            message,
        ), f"kind {kind!r}"
        assert error.needs_human is (code == "needs_human"), f"kind {kind!r}"
        expected: dict[str, object] = {"code": code, "message": message}
        if code == "needs_human":
            expected["needs_human"] = True
        assert public_query_error(error) == expected, f"kind {kind!r}"


def test_id_kinds_render_safe_ids() -> None:
    cases: tuple[tuple[QueryErrorKind, int | str, str], ...] = (
        (K.BILL_NOT_FOUND, 123, "Bill #123 not found."),
        (K.BILL_NOT_FOUND, "123", "Bill #123 not found."),
        (K.PIPELINE_RUN_NOT_FOUND, 42, "Pipeline run #42 not found."),
        (
            K.PIPELINE_RUN_NOT_FOUND,
            999_999_999_999,
            "Pipeline run #999999999999 not found.",
        ),
    )
    for kind, ident, expected in cases:
        error = AgentQueryError(kind, id=ident)
        assert error.code == "resource_not_found", f"case ({kind!r}, {ident!r})"
        assert public_query_error(error)["message"] == expected, (
            f"case ({kind!r}, {ident!r})"
        )


def test_unsafe_ids_fall_back_without_echo() -> None:
    unsafe_idents: tuple[int | str, ...] = (
        "missing",
        4111111111111111,
        "4111111111111111",
        10**12,
        -1,
        True,
        "12a",
    )
    for kind in ID_KINDS:
        for ident in unsafe_idents:
            message = public_query_error(AgentQueryError(kind, id=ident))["message"]
            assert message == "The requested resource was not found.", (
                f"case ({kind!r}, {ident!r})"
            )
            assert str(ident) not in message, f"leaked {ident!r} for {kind!r}"


def test_already_running_names_only_a_safe_run_id() -> None:
    run_id = "0b7c2a9e-51d4-4f3a-9c1e-6a8d2b4f7e10"
    unnamed = "A pipeline run is already in progress; retry after it finishes."
    named = AgentQueryError(K.PIPELINE_ALREADY_RUNNING, id=run_id)
    assert named.message == (
        f"Pipeline run {run_id} is already in progress; retry after it finishes."
    )

    unsafe: tuple[int | str | None, ...] = (
        None,
        "existing-run",
        4111111111111111,
        f"{run_id} extra",
        # UUID shape, but its first groups read as a card number.
        "41111111-1111-1111-8111-aaaaaaaaaaaa",
    )
    for ident in unsafe:
        error = AgentQueryError(K.PIPELINE_ALREADY_RUNNING, id=ident)
        assert error.message == unnamed, f"case {ident!r}"


def test_constructor_enforces_kind_and_id_contract() -> None:
    with pytest.raises(TypeError):
        AgentQueryError(K.BILL_NOT_FOUND)
    with pytest.raises(TypeError):
        AgentQueryError(K.INVALID_ARGUMENT, id=1)
    with pytest.raises(TypeError):
        AgentQueryError("resource_not_found")  # type: ignore[arg-type]


class _Model(BaseModel):
    value: int


def test_unexpected_validation_error_projects_invalid_data() -> None:
    with pytest.raises(ValidationError) as caught:
        _Model(value="x")  # type: ignore[arg-type]

    assert public_unexpected_error(caught.value) == {
        "code": "needs_human",
        "message": "Database contains invalid data; human review required.",
        "needs_human": True,
    }


def test_unexpected_other_error_projects_query_failed_without_detail() -> None:
    payload = public_unexpected_error(
        RuntimeError("SELECT * FROM secrets WHERE pw='x'")
    )

    assert payload == {
        "code": "needs_human",
        "message": "Agent query failed; manual review and check required.",
        "needs_human": True,
    }
