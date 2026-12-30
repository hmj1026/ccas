"""Tests cannot reach the real settings or data of the checkout.

Past incidents: the host-services suite overwrote a developer's ``.env``
(``787653f``), and session tests created ``backend/data/secrets/master.key`` in
every worktree while scheduler tests touched the live ``scheduler-heartbeat``.
"""

import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from ccas.config import Settings
from tests.checkout_guard import (
    BACKEND_ROOT,
    CheckoutAccessError,
    fail_on_checkout_access,
)

_PROBE = BACKEND_ROOT / "data" / "guard-probe"


def test_default_settings_paths_are_outside_the_checkout() -> None:
    settings = Settings(_env_file=None, api_token="test-token")
    inside = {
        name: value
        for name in type(settings).model_fields
        if str(BACKEND_ROOT.parent) in str(value := getattr(settings, name))
    }
    assert inside == {}


@pytest.mark.parametrize(
    "access",
    [
        lambda: _PROBE.write_text("x"),
        lambda: _PROBE.mkdir(),
        lambda: os.utime(_PROBE),
        lambda: sqlite3.connect(_PROBE),
        lambda: (BACKEND_ROOT.parent / ".env").read_text(),
        lambda: Path("data/guard-probe").write_text("x"),
        lambda: os.open("data/guard-probe", os.O_WRONLY | os.O_CREAT),
        lambda: shutil.rmtree("data/guard-probe"),
    ],
    ids=[
        "write",
        "mkdir",
        "touch",
        "database",
        "read-env",
        "relative-write",
        "relative-os-open",
        "relative-rmtree",
    ],
)
def test_checkout_access_fails_the_test(
    access: Callable[[], object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(BACKEND_ROOT)
    with pytest.raises(AssertionError, match="build_test_settings"):
        with fail_on_checkout_access():
            with pytest.raises(CheckoutAccessError):
                access()
    assert not _PROBE.exists()


def test_temporary_paths_stay_usable(tmp_path: Path) -> None:
    with fail_on_checkout_access():
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "file").write_text("x")
        (tmp_path / ".env").write_text("x")
        shutil.rmtree(tmp_path)
