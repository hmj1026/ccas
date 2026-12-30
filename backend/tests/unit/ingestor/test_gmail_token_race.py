"""Token refresh, re-authorization and disconnect must not overwrite each other."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ccas.ingestor import auth
from ccas.ingestor.gmail_connection import GmailConnectionService, GmailOAuthConfig
from ccas.storage.oauth_secrets import read_token_payload, write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager
from tests.hang_guard import HANG_GUARD_SECONDS

_OLD = "1//old-refresh"
_NEW = "1//new-refresh"


@pytest.fixture
def manager(tmp_path: Path) -> MasterKeyManager:
    return MasterKeyManager(tmp_path / "master.key")


@pytest.fixture
def token(tmp_path: Path, manager: MasterKeyManager) -> Path:
    path = tmp_path / "token.json"
    write_encrypted_token_file(
        path, json.dumps({"token": "ya29.old", "refresh_token": _OLD}), manager
    )
    return path


class _Google:
    """Only ``revoke`` is reached by these tests."""

    def __init__(self, on_revoke: Callable[[], None] = lambda: None) -> None:
        self.revoked: list[str] = []
        self._on_revoke = on_revoke

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)
        self._on_revoke()


def _service(
    token: Path, manager: MasterKeyManager, google: _Google
) -> GmailConnectionService:
    return GmailConnectionService(
        credentials_path=token.with_name("credentials.json"),
        token_path=token,
        manager=manager,
        google=google,  # type: ignore[arg-type]
        config=GmailOAuthConfig("http://localhost/cb", (), timedelta(minutes=1), ""),
    )


def _credentials(on_refresh: Callable[[], None] = lambda: None) -> MagicMock:
    creds = MagicMock(valid=False, expired=True, refresh_token=_OLD)
    creds.to_json.return_value = json.dumps({"token": "ya29.x", "refresh_token": _OLD})
    creds.refresh.side_effect = lambda _request: on_refresh()
    return creds


def _refresh(entry: str, token: Path, manager: MasterKeyManager, creds: MagicMock):
    with (
        patch("ccas.ingestor.auth.Request"),
        patch(
            "ccas.ingestor.auth.Credentials.from_authorized_user_info",
            return_value=creds,
        ),
    ):
        return getattr(auth, entry)("credentials.json", str(token), manager=manager)


@pytest.mark.parametrize("entry", ["verify_credentials", "load_credentials"])
@pytest.mark.parametrize("change", ["disconnect", "reauthorize"])
def test_change_during_refresh_write_back_wins(
    token: Path,
    manager: MasterKeyManager,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    change: str,
) -> None:
    """A change that arrives after the comparison waits, then has the last word."""

    def apply_change() -> None:
        if change == "disconnect":
            asyncio.run(_service(token, manager, _Google()).revoke())
        else:
            auth.save_authorized_token(
                token, json.dumps({"refresh_token": _NEW}), manager
            )

    done = threading.Event()
    worker = threading.Thread(target=lambda: (apply_change(), done.set()))
    real_matches = auth._token_matches_refresh_token
    finished_early: list[bool] = []

    def change_right_after_comparison(*args: object) -> bool:
        matches = real_matches(*args)  # type: ignore[arg-type]
        worker.start()
        finished_early.append(done.wait(0.5))
        return matches

    monkeypatch.setattr(
        auth, "_token_matches_refresh_token", change_right_after_comparison
    )
    _refresh(entry, token, manager, _credentials())
    worker.join(HANG_GUARD_SECONDS)

    assert done.is_set()
    assert finished_early == [False]
    if change == "disconnect":
        assert not token.exists()
    else:
        assert read_token_payload(token, manager)["refresh_token"] == _NEW


@pytest.mark.parametrize("entry", ["verify_credentials", "load_credentials"])
def test_lock_is_free_during_the_network_refresh(
    token: Path, manager: MasterKeyManager, entry: str
) -> None:
    acquired: list[bool] = []

    def probe_lock() -> None:
        fd = os.open(auth.auth_status_lock_path(token), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired.append(True)
        finally:
            os.close(fd)

    _refresh(entry, token, manager, _credentials(probe_lock))
    assert acquired == [True]


async def test_disconnect_keeps_an_authorization_made_during_the_google_call(
    token: Path, manager: MasterKeyManager
) -> None:
    def reauthorize() -> None:
        auth.save_authorized_token(token, json.dumps({"refresh_token": _NEW}), manager)

    google = _Google(reauthorize)
    await _service(token, manager, google).revoke()

    assert google.revoked == ["ya29.old"]
    assert read_token_payload(token, manager)["refresh_token"] == _NEW


async def test_disconnect_still_revokes_when_the_status_file_cannot_be_cleared(
    token: Path, manager: MasterKeyManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "_write_state", MagicMock(side_effect=OSError("full")))
    google = _Google()
    await _service(token, manager, google).revoke()

    assert not token.exists()
    assert google.revoked == ["ya29.old"]


def test_saved_authorization_stands_when_the_status_file_cannot_be_cleared(
    token: Path, manager: MasterKeyManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth, "_write_state", MagicMock(side_effect=OSError("full")))
    auth.save_authorized_token(token, json.dumps({"refresh_token": _NEW}), manager)

    assert read_token_payload(token, manager)["refresh_token"] == _NEW
