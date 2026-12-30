"""Gmail API 呼叫的 exponential backoff retry。

針對暫時性錯誤（429、特定 403 quota reason、5xx 伺服器錯誤）自動重試，
非暫時性錯誤直接拋出。
"""

import json
import logging
import random
import time
from collections.abc import Callable

from googleapiclient.errors import HttpError

from ccas.errors import CcasError

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_BACKOFF_SECONDS = (1, 2, 4)
_QUOTA_ERROR_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
_QUOTA_BACKOFF_BASE_SECONDS = 1.0
_QUOTA_BACKOFF_CAP_SECONDS = 60.0
_MAX_QUOTA_ATTEMPTS = 8


class GmailApiError(CcasError):
    """Gmail API 呼叫失敗；只帶 HTTP 狀態碼，可安全寫入日誌與畫面。

    Google 的 ``HttpError`` 帶有請求 URL（含搜尋條件）與回應本文，
    因此不得離開本模組。
    """

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"Gmail API HTTP {status}")


def _structured_error_reasons(exc: HttpError) -> tuple[str, ...]:
    """回傳 Google API 錯誤本文中 errors[].reason 的值。"""
    # HttpError.reason 是外層 error.message；quota reason 在原始 JSON 本文中。
    try:
        payload = json.loads(exc.content.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return ()

    if not isinstance(payload, dict):
        return ()
    error = payload.get("error")
    if not isinstance(error, dict):
        return ()
    errors = error.get("errors")
    if not isinstance(errors, list):
        return ()

    reasons: list[str] = []
    for item in errors:
        if not isinstance(item, dict):
            continue
        reason = item.get("reason")
        if isinstance(reason, str) and reason:
            reasons.append(reason)
    return tuple(reasons)


def _quota_backoff_seconds(retry_index: int) -> float:
    """以 exponential backoff 與 ±50% jitter 計算 quota 等待時間。"""
    base_delay = min(
        _QUOTA_BACKOFF_BASE_SECONDS * (2**retry_index),
        _QUOTA_BACKOFF_CAP_SECONDS,
    )
    jittered_delay = random.uniform(base_delay * 0.5, base_delay * 1.5)
    return min(jittered_delay, _QUOTA_BACKOFF_CAP_SECONDS)


def call_with_retry[T](fn: Callable[[], T]) -> T:
    """執行 Gmail API 呼叫，遇暫時性錯誤自動重試。

    429 與 Google API per-minute quota 403 最多執行 8 次，使用 capped jittered
    exponential backoff；5xx 維持短 backoff。其他 HTTP 錯誤直接拋出。

    Args:
        fn: 無參數 callable，呼叫 Gmail API 並回傳結果。

    Returns:
        fn() 的回傳值。

    Raises:
        GmailApiError: 超過重試次數或非暫時性錯誤。
    """
    try:
        return _call_with_retry(fn)
    except HttpError as exc:
        status = exc.resp.status
    # Raised outside the handler so the HttpError is not even its __context__.
    raise GmailApiError(status)


def _call_with_retry[T](fn: Callable[[], T]) -> T:
    attempt_count = 0
    quota_retry_count = 0
    server_error_retry_count = 0

    while True:
        attempt_count += 1
        try:
            return fn()
        except HttpError as exc:
            status = exc.resp.status
            reasons = _structured_error_reasons(exc)
            is_quota_error = status == 429 or (
                status == 403
                and any(reason in _QUOTA_ERROR_REASONS for reason in reasons)
            )

            if is_quota_error:
                if attempt_count >= _MAX_QUOTA_ATTEMPTS:
                    raise
                delay = _quota_backoff_seconds(quota_retry_count)
                quota_retry_count += 1
                reason = ",".join(reasons) or "unspecified"
            elif status in _RETRYABLE_STATUS_CODES - {429}:
                # Preserve the existing 3-attempt short retry behavior for 5xx.
                if (
                    server_error_retry_count >= len(_BACKOFF_SECONDS) - 1
                    or attempt_count >= _MAX_QUOTA_ATTEMPTS
                ):
                    raise
                delay = _BACKOFF_SECONDS[server_error_retry_count]
                server_error_retry_count += 1
                reason = ",".join(reasons) or "unspecified"
            else:
                raise

            logger.warning(
                "Gmail API 呼叫失敗 (HTTP %d, reason=%s)，%.2fs 後重試 (attempt %d)",
                status,
                reason,
                delay,
                attempt_count,
            )
            time.sleep(delay)
