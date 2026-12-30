"""Telegram 訊息共用模組。

集中 sendMessage API 封裝與純函式訊息 rendering，
供 bot、scheduler、API router 等模組共用，避免依賴 bot 框架狀態。

- send_message: exponential backoff retry（429 / 5xx 自動重試）
- render_*: 純函式訊息格式化
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, NamedTuple, Protocol

import httpx

from ccas.shared.due_date import format_due_date

if TYPE_CHECKING:
    from datetime import date

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3
_BASE_DELAY = 1.0  # seconds
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class TelegramRejectedError(RuntimeError):
    """Telegram explicitly reported that the message was rejected."""


_REDACTED_SEND_URL = "https://api.telegram.org/bot[REDACTED]/sendMessage"


def _redacted_request(request: httpx.Request | None) -> httpx.Request:
    method = request.method if request is not None else "POST"
    return httpx.Request(method=method, url=_REDACTED_SEND_URL)


async def send_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    max_retries: int = _MAX_RETRIES,
    require_confirmation: bool = False,
    base_delay: float = _BASE_DELAY,
    http_client: httpx.AsyncClient | None = None,
) -> dict:
    """透過 Telegram Bot API 發送訊息，含 exponential backoff retry。

    針對 429 與 5xx 狀態碼自動重試（最多 3 次，間隔 1s/2s/4s）。
    非暫時性錯誤（如 4xx）不重試，直接拋出不含明文 bot_token / URL 的安全例外。

    Args:
        bot_token: Telegram Bot API 權杖。
        chat_id: 目標聊天室 ID。
        text: 訊息內容。
        max_retries: 最大重試次數。
        base_delay: 基礎延遲秒數。
        http_client: 可選的 httpx 非同步客戶端（測試注入用）。

    Returns:
        Telegram API 回應 JSON。

    Raises:
        httpx.HTTPStatusError: 非暫時性錯誤或重試次數用盡（已遮罩 URL）。
        httpx.RequestError: 連線／逾時錯誤（已遮罩 URL）。
    """
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}

    async def _do_send(client: httpx.AsyncClient) -> dict:
        last_error: httpx.HTTPStatusError | None = None

        for attempt in range(max_retries + 1):
            try:
                response = await client.post(url, json=payload)
            except httpx.HTTPError as exc:
                safe_req = (
                    _redacted_request(exc.request)
                    if isinstance(exc, httpx.RequestError)
                    else _redacted_request(None)
                )
                raise httpx.RequestError(
                    f"Telegram API request failed ({type(exc).__name__})",
                    request=safe_req,
                ) from None

            if require_confirmation:
                body = response.json()
                if isinstance(body, dict):
                    if response.status_code == 200 and body.get("ok") is True:
                        return body
                    if 400 <= response.status_code < 500 and body.get("ok") is False:
                        raise TelegramRejectedError(
                            f"Telegram rejected: {response.status_code}"
                        )
                raise RuntimeError("Telegram delivery could not be confirmed")

            if response.status_code == 200:
                return response.json()

            safe_error = httpx.HTTPStatusError(
                message=f"Telegram API error: {response.status_code}",
                request=_redacted_request(response.request),
                response=response,
            )
            if response.status_code not in _RETRYABLE_STATUS_CODES:
                raise safe_error

            last_error = safe_error

            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                logger.warning(
                    "Telegram API %d, retry %d/%d after %.1fs",
                    response.status_code,
                    attempt + 1,
                    max_retries,
                    delay,
                )
                await asyncio.sleep(delay)

        logger.error("Telegram API failed after %d retries", max_retries)
        raise last_error  # type: ignore[misc]

    if http_client is not None:
        return await _do_send(http_client)

    async with httpx.AsyncClient() as client:
        return await _do_send(client)


class _ForeignBalanceLike(Protocol):
    @property
    def currency(self) -> str: ...
    @property
    def total_amount(self) -> Decimal | str: ...


def _format_amount_summary(
    total_amount: int,
    foreign_balances: Sequence[_ForeignBalanceLike] | None = None,
) -> str:
    base = f"${total_amount:,}"
    if not foreign_balances:
        return base
    parts = [base]
    for balance in foreign_balances:
        amount = (
            balance.total_amount
            if isinstance(balance.total_amount, Decimal)
            else Decimal(balance.total_amount)
        )
        parts.append(f"{balance.currency} {amount:,f}")
    return " / ".join(parts)


def render_new_bill_notification(
    bank_name: str,
    billing_month: str,
    total_amount: int,
    due_date: date | None,
    *,
    foreign_balances: Sequence[_ForeignBalanceLike] | None = None,
) -> str:
    """格式化新帳單解析完成通知。

    接收純量參數（而非 ``Bill`` ORM 物件），讓 ``session.commit()`` 後
    已 expire 的 ORM 物件呼叫端（如 pipeline notify stage）也能共用，
    避免訊息格式在多條路徑間靜默發散。

    Args:
        bank_name: 銀行名稱。
        billing_month: 帳單月份（YYYY-MM）。
        total_amount: 應繳金額（NTD 元）。
        due_date: 繳費到期日；無需繳款的帳單為 None，顯示為「無需繳款」。
        foreign_balances: 非臺幣應繳餘額清單（選填）。

    Returns:
        通知訊息文字。
    """
    amount_text = _format_amount_summary(total_amount, foreign_balances)
    return (
        f"新帳單已解析\n\n"
        f"銀行：{bank_name}\n"
        f"帳單月份：{billing_month}\n"
        f"應繳金額：{amount_text}\n"
        f"到期日：{format_due_date(due_date)}"
    )


def render_due_reminder(
    bank_name: str,
    total_amount: int,
    due_date: date | None,
    bill_id: int,
    days_until_due: int,
    *,
    foreign_balances: Sequence[_ForeignBalanceLike] | None = None,
) -> str:
    """格式化到期提醒訊息。

    接收純量參數（而非 ``Bill`` ORM 物件），與 ``render_new_bill_notification``
    一致，讓 ``session.commit()`` / ``rollback()`` 後已 expire 的 ORM 呼叫端
    （如 pipeline / scheduler）也能共用，避免 MissingGreenlet 並防止訊息格式
    在多條路徑間靜默發散。

    Args:
        bank_name: 銀行名稱。
        total_amount: 應繳金額（NTD 元）。
        due_date: 繳費到期日。
        bill_id: 帳單 ID（供 /paid 指令引用）。
        days_until_due: 距離到期的天數。
        foreign_balances: 非臺幣應繳餘額清單（選填）。

    Returns:
        提醒訊息文字。
    """
    if days_until_due <= 0:
        urgency = "今天到期"
    elif days_until_due == 1:
        urgency = "明天到期"
    else:
        urgency = f"{days_until_due} 天後到期"
    amount_text = _format_amount_summary(total_amount, foreign_balances)
    return (
        f"繳費提醒\n\n"
        f"銀行：{bank_name}\n"
        f"應繳金額：{amount_text}\n"
        f"到期日：{format_due_date(due_date)}（{urgency}）\n\n"
        f"使用 /paid {bill_id} 標記已繳"
    )


class ParseFailureLine(NamedTuple):
    """一份解析失敗的帳單附件在通知中的一行。"""

    bank_name: str
    filename: str
    error_reason: str | None


_PARSE_FAILURE_MAX_LINES = 20
_PARSE_FAILURE_REASON_MAX_CHARS = 200


def render_parse_failure_notification(failures: Sequence[ParseFailureLine]) -> str:
    """格式化解析失敗通知：多份帳單附件合併為一則訊息。

    最多列出 20 份（其餘以「…及其他 N 份」帶過），每份失敗原因截斷為 200 字，
    確保訊息低於 Telegram 4096 字元上限。

    Args:
        failures: 本次負責通知的解析失敗附件。

    Returns:
        異常通知訊息文字。
    """
    lines = [f"帳單解析失敗（{len(failures)} 份）", ""]
    for index, failure in enumerate(failures[:_PARSE_FAILURE_MAX_LINES], start=1):
        reason = (failure.error_reason or "未知錯誤")[:_PARSE_FAILURE_REASON_MAX_CHARS]
        lines.append(f"{index}. {failure.bank_name}｜{failure.filename}")
        lines.append(f"   原因：{reason}")
    remaining = len(failures) - _PARSE_FAILURE_MAX_LINES
    if remaining > 0:
        lines.append(f"…及其他 {remaining} 份")
    lines.extend(["", "請人工確認並重新處理。"])
    return "\n".join(lines)


def render_gmail_auth_alert(error_code: str, consecutive_failures: int) -> str:
    """渲染 Gmail 授權失效或連續驗證失敗的 Telegram 告警訊息。"""
    if error_code in ("invalid_grant", "token_invalid"):
        return (
            "Gmail 授權已失效，"
            "帳單匯入已停止\n\n"
            f"原因代碼：{error_code}\n"
            "請至設定頁重新授權：/setup/gmail"
        )
    return (
        f"Gmail 授權連續驗證失敗（{consecutive_failures} 次），"
        "帳單匯入可能已停止\n\n"
        f"原因代碼：{error_code}\n"
        "請檢查網路連線，"
        "或至設定頁重新驗證授權：/setup/gmail"
    )


def render_gmail_expiry_reminder(expires_at: datetime) -> str:
    """渲染 Google OAuth Testing 模式授權到期前的 Telegram 提醒訊息。"""
    stamp = expires_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "Gmail 授權即將到期\n\n"
        "此部署標示為 Google OAuth Testing 模式，"
        f"授權將於 {stamp} 前後失效。\n"
        "請至設定頁重新授權：/setup/gmail\n"
        "若要長期使用，"
        "請將 OAuth 應用程式改為 "
        "In production（見 docs/gmail-setup.md）。"
    )
