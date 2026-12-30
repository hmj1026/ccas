"""Gmail API retry 行為的單元測試。"""

import json
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from ccas.ingestor.retry import GmailApiError, call_with_retry


def _make_http_error(status: int, reason: str | None = "backendError") -> HttpError:
    """建立帶有 Google API JSON 錯誤內容的 HttpError。"""
    resp = MagicMock()
    resp.status = status
    resp.reason = "Request failed"
    if reason is None:
        content = b"error"
    else:
        content = json.dumps(
            {
                "error": {
                    "errors": [{"domain": "usageLimits", "reason": reason}],
                    "code": status,
                    "message": "Request failed",
                }
            }
        ).encode()
    return HttpError(resp=resp, content=content)


class TestCallWithRetry:
    """call_with_retry() 的測試案例。"""

    def test_success_on_first_attempt(self):
        """第一次就成功，只呼叫一次。"""
        fn = MagicMock(return_value="ok")
        result = call_with_retry(fn)
        assert result == "ok"
        assert fn.call_count == 1

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform", return_value=1.0)
    def test_retries_on_429(self, mock_uniform, mock_sleep):
        """429 rate limit 時重試，第二次成功。"""
        fn = MagicMock(side_effect=[_make_http_error(429), "ok"])
        result = call_with_retry(fn)
        assert result == "ok"
        assert fn.call_count == 2
        mock_sleep.assert_called_once_with(1.0)
        mock_uniform.assert_called_once_with(0.5, 1.5)

    @patch("ccas.ingestor.retry.time.sleep")
    def test_retries_on_5xx(self, mock_sleep):
        """5xx 錯誤時持續重試，用盡後拋出。"""
        fn = MagicMock(
            side_effect=[
                _make_http_error(500),
                _make_http_error(502),
                _make_http_error(503),
            ]
        )
        with pytest.raises(GmailApiError):
            call_with_retry(fn)
        assert fn.call_count == 3
        # 用盡重試時，最後一次失敗後直接放棄，不再 sleep（省去無謂等待）：
        # 3 次嘗試僅有 2 段 backoff（1s、2s）。
        assert mock_sleep.call_args_list == [((1,),), ((2,),)]

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform", return_value=1.0)
    def test_retries_on_403_rate_limit_exceeded(self, mock_uniform, mock_sleep):
        """403 rateLimitExceeded 時重試，第二次成功。"""
        fn = MagicMock(side_effect=[_make_http_error(403, "rateLimitExceeded"), "ok"])
        result = call_with_retry(fn)
        assert result == "ok"
        assert fn.call_count == 2
        mock_sleep.assert_called_once_with(1.0)
        mock_uniform.assert_called_once_with(0.5, 1.5)

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform", return_value=1.0)
    def test_retries_on_403_user_rate_limit_exceeded(self, mock_uniform, mock_sleep):
        """403 userRateLimitExceeded 時重試，第二次成功。"""
        fn = MagicMock(
            side_effect=[_make_http_error(403, "userRateLimitExceeded"), "ok"]
        )
        result = call_with_retry(fn)
        assert result == "ok"
        assert fn.call_count == 2
        mock_sleep.assert_called_once_with(1.0)
        mock_uniform.assert_called_once_with(0.5, 1.5)

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform")
    def test_no_retry_on_403_with_other_reason(self, mock_uniform, mock_sleep):
        """其他 403 reason 不重試，直接拋出。"""
        fn = MagicMock(side_effect=_make_http_error(403, "insufficientPermissions"))
        with pytest.raises(GmailApiError):
            call_with_retry(fn)
        assert fn.call_count == 1
        mock_sleep.assert_not_called()
        mock_uniform.assert_not_called()

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform")
    def test_no_retry_on_403_with_unparseable_body(self, mock_uniform, mock_sleep):
        """無法解析錯誤內容的 403 不重試。"""
        fn = MagicMock(side_effect=_make_http_error(403, reason=None))
        with pytest.raises(GmailApiError):
            call_with_retry(fn)
        assert fn.call_count == 1
        mock_sleep.assert_not_called()
        mock_uniform.assert_not_called()

    def test_no_retry_on_404(self):
        """非暫時性錯誤（404）不重試，直接拋出。"""
        fn = MagicMock(side_effect=_make_http_error(404))
        with pytest.raises(GmailApiError):
            call_with_retry(fn)
        assert fn.call_count == 1

    @patch("ccas.ingestor.retry.time.sleep")
    @patch(
        "ccas.ingestor.retry.random.uniform",
        side_effect=lambda low, high: (low + high) / 2,
    )
    def test_backoff_sequence(self, mock_uniform, mock_sleep):
        """驗證 429 backoff 間隔序列為 1s, 2s。"""
        fn = MagicMock(side_effect=[_make_http_error(429), _make_http_error(429), "ok"])
        result = call_with_retry(fn)
        assert result == "ok"
        assert mock_sleep.call_args_list == [
            ((1.0,),),
            ((2.0,),),
        ]
        assert mock_uniform.call_count == 2

    @patch("ccas.ingestor.retry.time.sleep")
    @patch("ccas.ingestor.retry.random.uniform", side_effect=lambda _low, high: high)
    def test_quota_backoff_is_jittered_capped_and_exceeds_minute(
        self, mock_uniform, mock_sleep
    ):
        """Quota retry 可超過 60 秒累計等待，單次等待仍 capped。"""
        errors = [_make_http_error(429) for _ in range(8)]
        fn = MagicMock(side_effect=errors)

        with pytest.raises(GmailApiError) as exc_info:
            call_with_retry(fn)

        waits = [call.args[0] for call in mock_sleep.call_args_list]
        assert exc_info.value.status == 429
        assert fn.call_count == 8
        assert waits == [1.5, 3.0, 6.0, 12.0, 24.0, 48.0, 60.0]
        assert sum(waits) > 60
        assert all(wait <= 60 for wait in waits)
        assert mock_uniform.call_count == 7
