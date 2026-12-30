"""Agent services canonical Pydantic v2 schemas and envelopes.

All Agent-facing DTOs strictly adhere to the agent-mcp-interface and
reconciliation-identity specifications with extra="forbid".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.shared.schema_literals import (
    BudgetScopeLiteral,
    InvestmentErrorCodeLiteral,
    InvestmentStatementStatusLiteral,
    PipelineRunStatusLiteral,
    PipelineStageLiteral,
)
from ccas.shared.validation import NormalizedBankCode


def validate_billing_month(value: str) -> str:
    """Accept a real calendar month, preserving the existing year-query bounds."""
    if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", value):
        raise ValueError("Invalid billing month")
    date(int(value[:4]), int(value[5:]), 1)
    return value


BillingMonth = Annotated[
    str,
    Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$"),
    AfterValidator(validate_billing_month),
]


class AgentModel(BaseModel):
    """Base model for Agent DTOs with canonical JSON datetime output."""

    model_config = ConfigDict(extra="forbid")

    @field_serializer("*", when_used="json", check_fields=False)
    def _serialize_agent_value(self, value: Any) -> Any:
        """Serialize datetime values as UTC RFC3339 strings with ``Z``."""
        if not isinstance(value, datetime):
            return value
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=UTC)
        else:
            value = value.astimezone(UTC)
        return value


def validate_payload_safety(obj: Any) -> None:
    """Recursively validate that public payload contains no sensitive data."""
    from ccas.services.identity import contains_sensitive_data

    if isinstance(obj, str):
        if contains_sensitive_data(obj):
            raise AgentQueryError(QueryErrorKind.SENSITIVE_QUERY_RESULT)
    elif isinstance(obj, BaseModel):
        for field_name in type(obj).model_fields:
            value = getattr(obj, field_name)
            if field_name == "reconciliation_key" and isinstance(value, str):
                # The digits of an escape such as %87 would join those after it.
                value = unquote(value)
            validate_payload_safety(value)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and contains_sensitive_data(k):
                raise AgentQueryError(QueryErrorKind.SENSITIVE_QUERY_RESULT)
            validate_payload_safety(v)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            validate_payload_safety(item)


@dataclass
class ServiceProjection[T]:
    """Internal service projection seam.

    Carries the Agent Pydantic payload alongside internal `rest_metadata`
    which is used by REST compatibility adapters and excluded from public
    Agent DTO serialization.
    """

    payload: T
    rest_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_payload_safety(self.payload)


# --- Canonical Output DTOs ---


class Money(AgentModel):
    """Money representation in non-scientific decimal integer-dollar TWD string."""

    model_config = ConfigDict(extra="forbid", strict=True)

    currency: Literal["TWD"]
    value: str = Field(pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")


class ForeignCurrencyBalanceSchema(AgentModel):
    """Non-TWD statement balance attached to a bill."""

    model_config = ConfigDict(extra="forbid", strict=True)

    currency: str = Field(pattern=r"^[A-Z]{3}$")
    total_amount: str = Field(pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")
    min_payment: str | None = Field(default=None, pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")

    @field_validator("currency")
    @classmethod
    def _reject_twd(cls, value: str) -> str:
        if value == "TWD":
            raise ValueError("Foreign currency balance must not use TWD")
        return value


class PageMeta(AgentModel):
    """Canonical pagination metadata."""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)
    total_pages: int = Field(ge=1)
    has_next: bool


class AgentBill(AgentModel):
    """Canonical bill representation for Agent interfaces."""

    model_config = ConfigDict(extra="forbid")

    id: int
    bank_code: str
    bank_name: str | None
    billing_month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    total_amount: Money
    min_payment: int | None = None
    foreign_balances: list[ForeignCurrencyBalanceSchema] = Field(default_factory=list)
    closing_date: date | None = None
    due_date: date | None
    """None: the bank marked the bill 無需繳款; such a bill is always paid."""
    is_paid: bool
    created_at: datetime
    card_last4s: list[Annotated[str, Field(pattern=r"^[0-9]{4}$")]]
    reconciliation_key: str


class AgentTransaction(AgentModel):
    """Canonical transaction representation for Agent interfaces."""

    model_config = ConfigDict(extra="forbid")

    id: int
    bill_id: int
    trans_date: date
    posting_date: date | None
    merchant: str
    amount: Money
    original_amount: Money | None
    card_last4: Annotated[str, Field(pattern=r"^[0-9]{4}$")] | None
    category: str | None
    bank_code: str
    billing_month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    installment_current: int | None
    installment_total: int | None
    reconciliation_key: str


class BudgetCurrentPeriod(AgentModel):
    """Canonical budget current period spending status."""

    model_config = ConfigDict(extra="forbid")

    period_year_month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    amount: Money
    current_amount: Money
    percent: float
    threshold_breached: bool
    alert_threshold_percent: int = Field(ge=1, le=100)


class BudgetAssessment(AgentModel):
    """Requested billing month evaluated against current budget settings."""

    period_year_month: BillingMonth
    budget_basis: Literal["current_settings"]
    amount: Money
    spent_amount: Money
    percent: float
    threshold_breached: bool
    alert_threshold_percent: int = Field(ge=1, le=100)


class BudgetStatus(AgentModel):
    """Canonical budget status."""

    model_config = ConfigDict(extra="forbid")

    id: int
    scope: BudgetScopeLiteral
    scope_ref: str | None
    amount: Money
    alert_threshold_percent: int = Field(ge=1, le=100)
    enabled: bool
    current_period: BudgetCurrentPeriod | None
    assessment: BudgetAssessment | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PipelineStageSummary(AgentModel):
    """Canonical summary for a completed or failed pipeline stage."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    ok: int = Field(ge=0)
    fail: int = Field(ge=0)
    elapsed_ms: int = Field(ge=0)
    counts: dict[str, Annotated[int, Field(ge=0)]]
    errors: list[str]


class PipelineStatus(AgentModel):
    """Canonical pipeline run status."""

    model_config = ConfigDict(extra="forbid")

    id: str
    job_id: str
    status: PipelineRunStatusLiteral
    triggered_by: str
    params: dict[str, Any]
    current_stage: str | None
    current_stage_processed: int = Field(ge=0)
    current_stage_total: int = Field(ge=0)
    stage_summary: list[PipelineStageSummary]
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    needs_human: bool
    gmail_auth: GmailAuthSummary | None = None


# --- Success Envelope Classes ---


class BillsPage(AgentModel):
    """Envelope for list_bills tool result."""

    model_config = ConfigDict(extra="forbid")

    data: list[AgentBill]
    pagination: PageMeta


class BillResult(AgentModel):
    """Envelope for get_bill tool result."""

    model_config = ConfigDict(extra="forbid")

    data: AgentBill


class TransactionsPage(AgentModel):
    """Envelope for query_transactions tool result."""

    model_config = ConfigDict(extra="forbid")

    data: list[AgentTransaction]
    pagination: PageMeta


class PaymentDueResult(AgentModel):
    """Envelope for get_payment_due tool result."""

    model_config = ConfigDict(extra="forbid")

    data: list[AgentBill]


class BudgetStatusResult(AgentModel):
    """Envelope for budget_status tool result."""

    model_config = ConfigDict(extra="forbid")

    data: list[BudgetStatus]


class PipelineStatusResult(AgentModel):
    """Envelope for pipeline_status tool result."""

    model_config = ConfigDict(extra="forbid")

    data: PipelineStatus


# --- Input Validation Models ---


class ListBillsInput(BaseModel):
    """Input parameters for list_bills."""

    model_config = ConfigDict(extra="forbid", strict=True)

    month: BillingMonth | None = None
    year: int | None = Field(default=None, ge=2000, le=2099)
    bank_code: NormalizedBankCode | None = None
    status: Literal["all", "paid", "unpaid"] = "all"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class GetBillInput(BaseModel):
    """Input parameters for get_bill."""

    model_config = ConfigDict(extra="forbid", strict=True)

    bill_id: int = Field(ge=1)


class QueryTransactionsInput(BaseModel):
    """Input parameters for query_transactions."""

    model_config = ConfigDict(extra="forbid", strict=True)

    month: BillingMonth | None = None
    year: int | None = Field(default=None, ge=2000, le=2099)
    bank_code: NormalizedBankCode | None = None
    category: str | None = None
    q: str | None = Field(default=None, min_length=2)
    sort: Literal[
        "trans_date_asc",
        "trans_date_desc",
        "amount_asc",
        "amount_desc",
        "merchant_asc",
        "merchant_desc",
    ] = "trans_date_desc"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class EmptyInput(BaseModel):
    """Input parameters for parameterless tools (get_payment_due, pipeline_status)."""

    model_config = ConfigDict(extra="forbid", strict=True)


class BudgetStatusInput(BaseModel):
    """Input parameters for budget_status."""

    model_config = ConfigDict(extra="forbid", strict=True)

    scope: BudgetScopeLiteral | None = None
    include_current_period: bool = False
    month: BillingMonth | None = None


# --- Opt-in Operational Tool DTOs ---

PipelineStageName = PipelineStageLiteral


class GmailAuthSummary(AgentModel):
    """不含信箱與憑證的 Gmail 授權運作摘要。"""

    model_config = ConfigDict(extra="forbid")

    connected: bool
    credential_valid: bool
    alert_active: bool
    last_auth_error: str | None = None
    last_auth_error_at: datetime | None = None
    consecutive_failures: int = Field(default=0, ge=0)
    last_verified_at: datetime | None = None
    authorized_at: datetime | None = None
    testing_mode: bool = False
    authorization_expires_at: datetime | None = None
    expiry_reminder_active: bool = False
    last_successful_ingest_at: datetime | None = None


class GmailAuthStatus(AgentModel):
    """Safe, non-secret Gmail OAuth connection and validity status."""

    model_config = ConfigDict(extra="forbid")

    connected: bool
    credential_valid: bool
    email: str | None = None
    granted_scopes: list[str] = Field(default_factory=list)
    last_auth_error: str | None = None
    last_auth_error_at: datetime | None = None


class GmailAuthStatusResult(AgentModel):
    """Envelope for gmail_auth_status tool result."""

    model_config = ConfigDict(extra="forbid")

    data: GmailAuthStatus


class GmailAuthStatusInput(BaseModel):
    """Input parameters for gmail_auth_status."""

    model_config = ConfigDict(extra="forbid", strict=True)

    verify: bool = False


class TriggerBankPipelineStage(AgentModel):
    """Sanitized per-stage summary for a triggered bank pipeline run."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    ok: int = Field(ge=0)
    fail: int = Field(ge=0)
    counts: dict[str, Annotated[int, Field(ge=0)]]
    errors: list[str]


class TriggerBankPipelineOutcome(AgentModel):
    """Safe structured result of a synchronous single-bank pipeline run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    bank_code: str
    status: PipelineRunStatusLiteral
    terminal_reason: str | None
    total_seconds: float = Field(ge=0)
    stages: list[TriggerBankPipelineStage]
    error_message: str | None


class TriggerBankPipelineResult(AgentModel):
    """Envelope for trigger_bank_pipeline tool result."""

    model_config = ConfigDict(extra="forbid")

    data: TriggerBankPipelineOutcome


class TriggerBankPipelineInput(BaseModel):
    """Input parameters for trigger_bank_pipeline (single bank, confirm required)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    bank_code: NormalizedBankCode
    from_stage: PipelineStageName | None = None
    to_stage: PipelineStageName | None = None
    force: bool = False
    year: int | None = Field(default=None, ge=2000, le=2099)
    month: int | None = Field(default=None, ge=1, le=12)
    confirm: bool = False


# --- Opt-in Broker Statement DTOs ---

INVESTMENT_TEXT_DEFAULT_LIMIT = 20_000
INVESTMENT_TEXT_MAX_LIMIT = 50_000


class InvestmentStatementItem(AgentModel):
    """Broker statement metadata; mail-derived strings are masked."""

    id: int
    source_code: str
    broker_code: str
    document_type: str
    subject: str | None
    original_filename: str | None
    message_date: datetime | None
    status: InvestmentStatementStatusLiteral
    error_code: InvestmentErrorCodeLiteral | None
    password_rule_hint: str | None
    candidate_count: int = Field(ge=0)
    attempt_count: int = Field(ge=0)
    page_count: int | None
    text_chars: int | None
    updated_at: datetime


class InvestmentStatementsPage(AgentModel):
    """Envelope for list_investment_statements tool result."""

    data: list[InvestmentStatementItem]
    pagination: PageMeta


class InvestmentStatementText(AgentModel):
    """One slice of the masked statement text; offsets count characters."""

    statement: InvestmentStatementItem
    text: str
    offset: int = Field(ge=0)
    total_chars: int = Field(ge=0)
    next_offset: int | None


class InvestmentStatementTextResult(AgentModel):
    """Envelope for get_investment_statement_text tool result."""

    data: InvestmentStatementText


class RetryInvestmentStatementOutcome(AgentModel):
    """Result of a synchronous single-statement collection run."""

    run_id: str
    status: PipelineRunStatusLiteral
    error_message: str | None
    statement: InvestmentStatementItem


class RetryInvestmentStatementResult(AgentModel):
    """Envelope for retry_investment_statement tool result."""

    data: RetryInvestmentStatementOutcome


class ListInvestmentStatementsInput(BaseModel):
    """Input parameters for list_investment_statements."""

    model_config = ConfigDict(extra="forbid", strict=True)

    source_code: NormalizedBankCode | None = None
    status: InvestmentStatementStatusLiteral | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class GetInvestmentStatementTextInput(BaseModel):
    """Input parameters for get_investment_statement_text."""

    model_config = ConfigDict(extra="forbid", strict=True)

    statement_id: int = Field(ge=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(
        default=INVESTMENT_TEXT_DEFAULT_LIMIT, ge=1, le=INVESTMENT_TEXT_MAX_LIMIT
    )


class RetryInvestmentStatementInput(BaseModel):
    """Input parameters for retry_investment_statement (confirm required)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    statement_id: int = Field(ge=1)
    confirm: bool = False
