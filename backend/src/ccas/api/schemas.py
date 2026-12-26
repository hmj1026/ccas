"""API 回應與請求的 Pydantic Schema。

定義所有 API 端點的 request/response 模型，
統一使用 ``ApiResponse`` 信封格式。
"""

import re
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from ccas.services.schemas import ForeignCurrencyBalanceSchema
from ccas.shared.validation import NormalizedBankCode

# NOTE: 下列 Literal 的 SSOT 為 ccas.storage.models 的對應 StrEnum
# （StagedAttachmentStatus / PipelineRunStatus / PatternType / ReminderChannel /
# BudgetScope）。pyright 不接受動態 Literal，故保留顯式宣告；
# tests/unit/api/test_schema_enum_sync.py 保證兩者同步。
StagedAttachmentStatusLiteral = Literal[
    "staged",
    "decrypted",
    "decrypt_failed",
    "parsed",
    "parse_skipped",
    "parse_failed",
    "manual_review_needed",
    "failed",
    "fetch_expired",
    "fetch_credentials_missing",
]
PipelineRunStatusLiteral = Literal[
    "queued", "running", "succeeded", "failed", "cancelled"
]
PipelineStageLiteral = Literal["ingest", "decrypt", "parse", "classify", "notify"]

# 交易列表合法排序值（欄位 x 方向的笛卡兒積）；非法值由 FastAPI 直接回 422，
# 取代過去 _parse_sort 的靜默 fallback。
SortLiteral = Literal[
    "trans_date_asc",
    "trans_date_desc",
    "amount_asc",
    "amount_desc",
    "merchant_asc",
    "merchant_desc",
]

# -- 共用信封 --


class ApiResponse[T](BaseModel):
    """統一 API 回應信封。"""

    success: bool = True
    data: T
    message: str = ""


class PaginationMeta(BaseModel):
    """分頁 metadata。"""

    page: int
    page_size: int
    total: int
    total_pages: int


class PaginatedResponse[T](BaseModel):
    """含分頁的 API 回應信封。"""

    success: bool = True
    data: list[T]
    message: str = ""
    pagination: PaginationMeta


class ErrorResponse(BaseModel):
    """錯誤回應。"""

    success: bool = False
    message: str
    data: None = None


class SessionLoginRequest(BaseModel):
    """建立瀏覽器 session 的登入請求。"""

    token: str = Field(min_length=1)


class SessionStatus(BaseModel):
    """目前 session 驗證狀態。"""

    authenticated: bool


# -- Overview --


class UpcomingBillItem(BaseModel):
    """即將到期帳單摘要。"""

    id: int
    bank_code: str
    bank_name: str | None = None
    billing_month: str
    total_amount: int
    due_date: date
    is_paid: bool


class ReminderBannerItem(BaseModel):
    """Dashboard 付款提醒橫幅（未過期且帳單未繳）。"""

    bill_id: int
    bank_code: str
    bank_name: str | None = None
    total_amount: int
    due_date: date
    kind: str
    days_before: int | None
    is_test: bool


class OverviewData(BaseModel):
    """Overview 摘要資料。"""

    month: str
    total_spending: int
    total_paid: int
    total_unpaid: int
    upcoming_bills: list[UpcomingBillItem]
    reminder_banners: list[ReminderBannerItem] = Field(default_factory=list)


# -- Transactions --


class TransactionItem(BaseModel):
    """交易明細。"""

    id: int
    bill_id: int
    trans_date: date
    posting_date: date | None
    merchant: str
    amount: int
    currency: str
    original_amount: int | None
    card_last4: str | None
    category: str | None
    bank_code: str
    billing_month: str
    # 分期資訊：由 parser（如 fubon）解析後持久化於 ORM，預設 None 維持向後相容。
    installment_current: int | None = None
    installment_total: int | None = None


class TransactionDetailItem(TransactionItem):
    """交易詳情（bills-management-and-insights §3 / §9）含使用者編輯欄位。"""

    note: str | None
    manual_category_override: bool
    tags: list[str]
    merchant_alias: str
    updated_at: datetime


# Single tag: 1–100 chars, surrounding whitespace stripped (prevents both empty
# strings and pure-whitespace bypass of the length cap).
_TagStr = Annotated[
    str, StringConstraints(min_length=1, max_length=100, strip_whitespace=True)
]


class TransactionUpdateRequest(BaseModel):
    """``PUT /api/transactions/{id}`` request body（所有欄位皆可選）。

    若提供 ``category_id`` 則同步設 ``manual_category_override = true``。

    長度上限為 defense-in-depth，避免 token 洩漏後寫入過大內容打爆 DB／UI。
    """

    category_id: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=2000)
    # ``max_length`` on a list limits the element count; per-element length is
    # capped via TagStr so a single huge tag cannot bypass the DB/UI guard.
    tags: list[_TagStr] | None = Field(default=None, max_length=50)
    merchant_alias: str | None = Field(default=None, max_length=200)


class TransactionNoteRequest(BaseModel):
    """``POST /api/transactions/{id}/note`` request body。"""

    note: str = Field(default="", max_length=2000)


# -- Analytics --


class TrendItem(BaseModel):
    """月趨勢資料點。"""

    month: str
    total: int


class CategoryItem(BaseModel):
    """類別分布項目。"""

    category: str
    total: int


class BankItem(BaseModel):
    """銀行比較項目。"""

    bank_code: str
    bank_name: str | None = None
    total: int


# -- Bills --


class BillItem(BaseModel):
    """帳單資料。"""

    id: int
    bank_code: str
    bank_name: str | None = None
    billing_month: str
    total_amount: int
    min_payment: int | None = None
    foreign_balances: list[ForeignCurrencyBalanceSchema] = Field(default_factory=list)
    closing_date: date | None = None
    due_date: date | None
    """None: the bank marked the bill 無需繳款; such a bill is always paid."""
    is_paid: bool
    pdf_url: str | None
    created_at: datetime


class BillUpdateRequest(BaseModel):
    """帳單更新請求。"""

    is_paid: bool


# -- Staged Attachments --


class StagedAttachmentItem(BaseModel):
    """Gmail staging 附件處理狀態。

    暴露給前端的欄位刻意排除 ``staged_path`` 與 ``gmail_attachment_id``／
    ``gmail_part_id`` 等內部識別/檔案系統資訊，只保留足以在 UI 呈現
    附件狀態與原因所需的欄位。
    """

    id: int
    bank_code: str
    bank_name: str | None = None
    status: StagedAttachmentStatusLiteral
    original_filename: str
    message_date: datetime
    error_reason: str | None
    source_type: str
    created_at: datetime


# -- Settings: Banks --


class BankConfigItem(BaseModel):
    """銀行設定（不含 pdf_password_rule）。"""

    id: int
    bank_code: str
    bank_name: str
    gmail_filter: str
    active_parser_version: str
    is_active: bool


class BankConfigCreateRequest(BaseModel):
    """新增銀行設定請求。"""

    bank_code: NormalizedBankCode
    bank_name: str
    gmail_filter: str
    active_parser_version: str = "v1"
    is_active: bool = True


class BankConfigUpdateRequest(BaseModel):
    """更新銀行設定請求。"""

    is_active: bool | None = None
    active_parser_version: str | None = None


# -- Settings: Categories --


class CategoryKeywordItem(BaseModel):
    """分類關鍵字。"""

    id: int
    keyword: str
    category: str


class CategoryKeywordCreateRequest(BaseModel):
    """新增分類關鍵字請求。"""

    keyword: str = Field(min_length=1)
    category: str = Field(min_length=1)


class CategoryKeywordUpdateRequest(BaseModel):
    """更新分類關鍵字請求。"""

    keyword: str | None = Field(default=None, min_length=1)
    category: str | None = Field(default=None, min_length=1)


class PipelineTriggerRequest(BaseModel):
    """Pipeline 觸發請求參數。

    ``extra="forbid"``：拒絕未知欄位（422），避免打錯欄位名
    （如 ``bank_codes``）被靜默忽略而誤觸發全銀行 pipeline。
    """

    model_config = ConfigDict(extra="forbid")

    force: bool = False
    bank_code: NormalizedBankCode | None = None
    year: int | None = Field(default=None, ge=2000, le=2099)
    month: int | None = Field(default=None, ge=1, le=12)
    from_stage: PipelineStageLiteral | None = None
    to_stage: PipelineStageLiteral | None = None


class PipelineTriggerData(BaseModel):
    """Pipeline 觸發回應資料。"""

    job_id: str
    run_id: str


class PipelineStageEntry(BaseModel):
    """Pipeline 階段進度摘要。"""

    stage: str
    ok: int
    fail: int
    elapsed_ms: int
    counts: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)


class PipelineRunSummary(BaseModel):
    """Pipeline 執行紀錄列表項目。"""

    id: str
    job_id: str
    status: PipelineRunStatusLiteral
    triggered_by: str
    params: dict
    current_stage: str | None
    current_stage_processed: int
    current_stage_total: int
    stage_summary: list[PipelineStageEntry]
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class PipelineRunDetail(PipelineRunSummary):
    """Pipeline 執行紀錄詳情。"""


# -- Setup: Gmail OAuth Web flow --


class GmailCredentialsUploadResult(BaseModel):
    """credentials.json 上傳結果。"""

    saved_path: str
    client_id_last8: str  # 末 8 字元，用於 UI 顯示提示，不洩漏完整 ID


class GmailAuthorizeUrl(BaseModel):
    """OAuth authorize URL 與 state（前端跳轉用）。"""

    authorize_url: str
    state: str


class GmailConnectionStatus(BaseModel):
    """Gmail 連線狀態（不含 access token 本體）。"""

    connected: bool
    email: str | None = None
    granted_scopes: list[str] = []
    redirect_uri: str
    credential_valid: bool = False
    last_auth_error: str | None = None
    last_auth_error_at: datetime | None = None


# -- Setup: Bank management UI --


class SetupBankItem(BaseModel):
    """設定中心列表項：合併 ``bank_configs`` metadata 與 ``bank_settings`` 偏好。"""

    code: str
    display_name: str | None = None
    enabled: bool
    has_settings_row: bool
    metadata_missing: bool
    total_pdfs: int = 0
    last_ingest_at: datetime | None = None


class BankSettingsUpdateRequest(BaseModel):
    """``PUT /api/setup/banks/{code}`` request body。"""

    enabled: bool
    display_name: str | None = Field(default=None, max_length=128)
    notes: str | None = None


# -- Setup: PDF secrets management --

PdfSecretSource = Literal["db", "env", "none"]


class BankSecretCandidateInfo(BaseModel):
    """每銀行備用 PDF 密碼 metadata（不含明文或密文）。"""

    id: int
    label: str
    created_at: datetime


class BankSecretCandidateCreateRequest(BaseModel):
    """``POST /api/setup/secrets/{code}/candidates`` request body。"""

    password: str = Field(min_length=1)
    label: str = Field(default="", max_length=64)


class BankSecretCandidateDeleteResult(BaseModel):
    """``DELETE /api/setup/secrets/{code}/candidates/{candidate_id}`` response。"""

    bank_code: str
    deleted_id: int


class BankSecretStatus(BaseModel):
    """每銀行 PDF 密碼來源狀態（不含明文）。"""

    bank_code: str
    has_db_secret: bool
    has_env_secret: bool
    effective_source: PdfSecretSource
    extra_candidates: list[BankSecretCandidateInfo] = Field(default_factory=list)


class BankSecretWriteRequest(BaseModel):
    """``PUT /api/setup/secrets/{code}`` request body。"""

    password: str = Field(min_length=1)


class BankSecretWriteResult(BaseModel):
    """``PUT /api/setup/secrets/{code}`` response（不回明文）。"""

    bank_code: str
    effective_source: PdfSecretSource


class ImportFromEnvResult(BaseModel):
    """``POST /api/setup/secrets/import-from-env`` 結果摘要。"""

    imported: int
    skipped_already_in_db: int
    bank_codes_imported: list[str] = []


# -- Setup: Bank login credentials (P3-7) --

# 同 db/env/none 三態，但屬登入憑證網域（避免借用 PDF 密碼的 PdfSecretSource
# 名稱造成語意混淆）。
CredentialSource = Literal["db", "env", "none"]


class BankLoginCredentialStatus(BaseModel):
    """單一 ``(bank_code, credential_key)`` 登入憑證來源狀態（不含明文）。"""

    bank_code: str
    credential_key: str
    has_db_value: bool
    has_env_value: bool
    effective_source: CredentialSource


class BankLoginCredentialWriteRequest(BaseModel):
    """``PUT /api/setup/login-credentials/{bank}/{key}`` request body。"""

    value: str = Field(min_length=1)


class BankLoginCredentialWriteResult(BaseModel):
    """``PUT/DELETE`` login-credential 回應（不回明文）。"""

    bank_code: str
    credential_key: str
    effective_source: CredentialSource


class LoginCredentialImportResult(BaseModel):
    """``POST /api/setup/login-credentials/import-from-env`` 結果摘要。"""

    imported: int
    skipped_already_in_db: int
    credentials_imported: list[str] = []


# -- Setup: Admin token rotate --


class AdminTokenInfo(BaseModel):
    """``GET /api/setup/admin/token-info`` response（不洩漏完整 token）。"""

    last4: str
    created_at: datetime | None = None
    version: int


class AdminTokenRotateResult(BaseModel):
    """``POST /api/setup/admin/token-rotate`` response（一次性回傳新 token 明文）。"""

    token: str
    version: int
    last4: str


# -- bills-management-and-insights §4: User classification rules ---------------

PatternTypeLiteral = Literal["keyword", "exact", "regex"]

# audit P2 classify-regex-perf-and-redos：與前端 ``detectComplexRegex`` 啟發式維持
# SSOT（``settings-rules.tsx`` — 兩處 regex 必須完全一致），於 API 層拒收疑似
# catastrophic-backtracking 的 regex，杜絕直接打 API 繞過前端警示注入 ReDoS pattern。
#
# 命中條件：一個群組內含「量詞（+/*）或交替（|）」，且該群組外又接量詞（+/* 或 {n,}）。
# 涵蓋兩類經典 catastrophic backtracking：
#   - nested quantifier：``(a+)+``、``(a*)*``、``(a+){2,}``
#   - ambiguous alternation：``(a|b|ab)+``、``(\w|\w\w)+``
# 為過近似啟發式：對不重疊的安全交替（如 ``(?:VISA|MASTER)+``）會誤拒，屬可接受成本；
# 真正的精準防線是 ``user_rules.load()`` 期對每個 pattern 以惡意短字串做的 burn-in。
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*(?:[+*]|\|)[^)]*\)(?:[+*]|\{\d+,?\d*\})")

# regex pattern 與 test sample_text 的長度上限。catastrophic backtracking 為輸入長度的
# 指數/多項式函數；對未被啟發式攔下的殘餘 pattern，限制長度可收斂最壞情況的爆炸半徑。
_MAX_PATTERN_LENGTH = 200
_MAX_SAMPLE_TEXT_LENGTH = 500


def _reject_redos_regex(pattern: str | None, pattern_type: str | None) -> None:
    """偵測到疑似 ReDoS 的 regex（nested quantifier / ambiguous alternation）時
    raise ValueError（→ 422）。

    僅在 ``pattern_type == "regex"`` 時檢查；keyword/exact 不受影響。此為過近似
    啟發式，誤判時錯誤訊息指引使用者改寫。
    """
    if (
        pattern_type == "regex"
        and pattern is not None
        and _NESTED_QUANTIFIER_RE.search(pattern)
    ):
        raise ValueError(
            "regex 含巢狀量詞或模糊交替（如 (a+)+、(a|ab)+），可能造成 ReDoS；"
            "請改寫為非巢狀量詞且交替分支互不重疊"
        )


class ClassificationRuleItem(BaseModel):
    """單筆使用者自訂分類規則（含對應 category 名稱）。"""

    id: int
    pattern: str
    pattern_type: PatternTypeLiteral
    category_id: int
    category_name: str
    priority: int
    enabled: bool
    created_at: datetime
    updated_at: datetime


class ClassificationRuleCreateRequest(BaseModel):
    """``POST /api/rules`` request body。"""

    pattern: str = Field(min_length=1, max_length=_MAX_PATTERN_LENGTH)
    pattern_type: PatternTypeLiteral
    category_id: int = Field(ge=1)
    priority: int = Field(default=0)
    enabled: bool = Field(default=True)

    @model_validator(mode="after")
    def _validate_no_redos(self) -> ClassificationRuleCreateRequest:
        _reject_redos_regex(self.pattern, self.pattern_type)
        return self


class ClassificationRuleUpdateRequest(BaseModel):
    """``PUT /api/rules/{id}`` request body（所有欄位皆可選）。"""

    pattern: str | None = Field(
        default=None, min_length=1, max_length=_MAX_PATTERN_LENGTH
    )
    pattern_type: PatternTypeLiteral | None = None
    category_id: int | None = Field(default=None, ge=1)
    priority: int | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _validate_no_redos(self) -> ClassificationRuleUpdateRequest:
        # 部分更新只帶 pattern 而省略 pattern_type 時，schema 層無從得知 DB 既有
        # 型別；保守起見視為 regex 套用啟發式（對 keyword 規則略為過嚴，但
        # ReDoS 風險 > 誤拒成本，且 load 期 burn-in 為最終防線）。
        effective_type = self.pattern_type if self.pattern_type is not None else "regex"
        _reject_redos_regex(self.pattern, effective_type)
        return self


class ClassificationRuleTestRequest(BaseModel):
    """``POST /api/rules/test`` request body（即時 UI 預覽用）。"""

    pattern: str = Field(min_length=1, max_length=_MAX_PATTERN_LENGTH)
    pattern_type: PatternTypeLiteral
    sample_text: str = Field(max_length=_MAX_SAMPLE_TEXT_LENGTH)

    @model_validator(mode="after")
    def _validate_no_redos(self) -> ClassificationRuleTestRequest:
        _reject_redos_regex(self.pattern, self.pattern_type)
        return self


class ClassificationRuleTestResponse(BaseModel):
    """``POST /api/rules/test`` response。"""

    matches: bool


# -- Merchant corrections（商家名稱更正，ADR-0006）--

# 更正後的商家名稱：去除前後空白後 1–200 字（與 merchant_alias 上限一致）。
_CorrectedMerchantStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class MerchantTextItem(BaseModel):
    """``GET /api/merchant-corrections/texts`` 單筆：一段解析商家文字與其交易筆數。"""

    bank_code: str
    parsed_text: str
    transaction_count: int
    corrected_text: str | None
    correction_id: int | None


class MerchantCorrectionItem(BaseModel):
    """已保存的商家名稱更正，含目前套用的交易筆數。"""

    id: int
    bank_code: str
    parsed_text: str
    corrected_text: str
    transaction_count: int
    created_at: datetime
    updated_at: datetime


class MerchantCorrectionCreateRequest(BaseModel):
    """``POST /api/merchant-corrections`` request body。

    ``parsed_text`` 必須是解析商家文字原樣（不去空白），才能完全相等比對。
    """

    bank_code: NormalizedBankCode
    parsed_text: str = Field(min_length=1, max_length=500)
    corrected_text: _CorrectedMerchantStr


class MerchantCorrectionUpdateRequest(BaseModel):
    """``PUT /api/merchant-corrections/{id}`` request body。"""

    corrected_text: _CorrectedMerchantStr


class MerchantCorrectionApplyResult(BaseModel):
    """套用並記住的結果：更正本身、改寫的交易筆數與保留手動分類的筆數。"""

    correction: MerchantCorrectionItem
    updated_count: int
    manual_category_kept_count: int


# -- bills-management-and-insights §5: Reminder settings ----------------------

ReminderChannelLiteral = Literal["telegram", "ui_banner", "both", "none"]


class ReminderSettingItem(BaseModel):
    """單張帳單的提醒設定 + 帳單摘要（給設定頁列表用）。"""

    bill_id: int
    bank_code: str
    bank_name: str | None = None
    billing_month: str
    due_date: date
    is_paid: bool
    enabled: bool
    days_before: list[int]
    channel: ReminderChannelLiteral
    has_setting: bool


class ReminderSettingUpdateRequest(BaseModel):
    """``PUT /api/reminders/{bill_id}/settings`` request body（all optional）。"""

    enabled: bool | None = None
    days_before: list[int] | None = Field(default=None, max_length=10)
    channel: ReminderChannelLiteral | None = None


class ReminderTestResult(BaseModel):
    """``POST /api/reminders/{bill_id}/test`` response。"""

    sent: bool
    channel: ReminderChannelLiteral
    detail: str = ""


# -- bills-management-and-insights §6: Budgets --------------------------------

BudgetScopeLiteral = Literal["monthly_total", "monthly_category", "monthly_bank"]


class BudgetCurrentPeriod(BaseModel):
    """``GET /api/budgets/{id}/current-period`` response。"""

    budget_id: int
    period_year_month: str
    amount_ntd: int
    current_amount_ntd: int
    percent: float
    threshold_breached: bool
    alert_threshold_percent: int


class BudgetItem(BaseModel):
    """單筆預算設定。"""

    id: int
    scope: BudgetScopeLiteral
    scope_ref: str | None
    amount_ntd: int
    alert_threshold_percent: int
    enabled: bool
    created_at: datetime
    updated_at: datetime
    # ``?include_current_period=true`` 時內聯當月累計；其餘情境為 None（向下相容）。
    current_period: BudgetCurrentPeriod | None = None


class BudgetCreateRequest(BaseModel):
    """``POST /api/budgets`` request body。"""

    scope: BudgetScopeLiteral
    scope_ref: str | None = Field(default=None, max_length=64)
    amount_ntd: int = Field(ge=1)
    alert_threshold_percent: int = Field(default=80, ge=1, le=100)
    enabled: bool = Field(default=True)


class BudgetUpdateRequest(BaseModel):
    """``PUT /api/budgets/{id}`` request body（all optional）。"""

    scope: BudgetScopeLiteral | None = None
    scope_ref: str | None = Field(default=None, max_length=64)
    amount_ntd: int | None = Field(default=None, ge=1)
    alert_threshold_percent: int | None = Field(default=None, ge=1, le=100)
    enabled: bool | None = None


class BudgetAlertItem(BaseModel):
    """active 預算超支警示（給 banner / dashboard 用）。"""

    id: int
    budget_id: int
    scope: BudgetScopeLiteral
    scope_ref: str | None
    period_year_month: str
    threshold_breached_percent: int
    current_amount_ntd: int
    amount_ntd: int
    triggered_at: datetime
    acknowledged_at: datetime | None


# -- bills-management-and-insights §7: Insights v2 -----------------------------


class BankCompareItem(BaseModel):
    """``/api/analytics/compare/banks`` 單筆。"""

    bank_code: str
    bank_name: str | None = None
    total: int


class YearCompareItem(BaseModel):
    """``/api/analytics/compare/years`` 單筆。"""

    year: int
    value: int  # total or count, depending on metric


class TopMerchantItem(BaseModel):
    """``/api/analytics/top-merchants`` 單筆。"""

    merchant: str
    total: int
    count: int


class CategoryWithCompareItem(BaseModel):
    """``/api/analytics/categories/compare`` 月對月比較單筆。"""

    category: str
    total: int
    previous_total: int | None = None
    change_percent: float | None = None


YearMetricLiteral = Literal["total", "count"]
TopMerchantPeriodLiteral = Literal["year", "month", "all"]


# -- bills-management-and-insights §8: Exports ---------------------------------

ExportFormatLiteral = Literal["csv", "xlsx"]
