"""A failed Gmail call must not carry the search filter or Google's response.

``33a5d52`` and ``a94ea28`` each removed one log line that printed them, and the
first-page failure in ``ingestor/job.py`` still did. The error itself now has
nothing private in it, however a caller logs it.
"""

import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from googleapiclient.errors import HttpError

from ccas.ingestor.gmail_client import (
    download_attachment,
    get_message,
    search_messages,
)
from ccas.log import configure_logging
from tests.conftest import build_test_settings

_FILTER = "SYNTH_SECRET_FILTER"
_BODY = "SYNTH_PRIVATE_BODY"


def _failing_service(status: int) -> MagicMock:
    error = HttpError(
        httplib2.Response({"status": str(status), "reason": "error"}),
        f'{{"error": {{"message": "{_BODY}"}}}}'.encode(),
        uri=f"https://gmail.googleapis.com/gmail/v1/users/me/messages?q={_FILTER}",
    )
    service = MagicMock()
    messages = service.users().messages()
    messages.list.return_value.execute.side_effect = error
    messages.get.return_value.execute.side_effect = error
    messages.attachments().get.return_value.execute.side_effect = error
    return service


@pytest.mark.parametrize("status", [403, 503])
@pytest.mark.parametrize(
    "call",
    [
        lambda service: search_messages(service, _FILTER),
        lambda service: get_message(service, "m-1"),
        lambda service: download_attachment(service, "m-1", "a-1"),
    ],
    ids=["search", "message", "attachment"],
)
@patch("ccas.ingestor.retry.time.sleep")
def test_logging_a_gmail_failure_reveals_only_its_status(
    _sleep: MagicMock,
    call: Callable[[Any], object],
    status: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    try:
        call(_failing_service(status))
    except Exception as exc:
        logging.getLogger("caller").exception("failed: %s", exc)

    assert f"HTTP {status}" in caplog.text
    assert _FILTER not in caplog.text
    assert _BODY not in caplog.text


def test_debug_level_does_not_log_gmail_request_urls() -> None:
    """The development stack runs at DEBUG, where the client logs each URL."""
    root = logging.getLogger()
    client = logging.getLogger("googleapiclient")
    before = root.level, root.handlers[:], client.level
    try:
        configure_logging(build_test_settings(log_level="DEBUG"))
        discovery = logging.getLogger("googleapiclient.discovery")
        assert not discovery.isEnabledFor(logging.DEBUG)
        assert discovery.isEnabledFor(logging.WARNING)
        configure_logging(build_test_settings(log_level="ERROR"))
        assert not discovery.isEnabledFor(logging.WARNING)
    finally:
        root.setLevel(before[0])
        root.handlers[:] = before[1]
        client.setLevel(before[2])
