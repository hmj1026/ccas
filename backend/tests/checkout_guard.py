"""Keep tests away from the settings and data of the checkout they run in.

A developer's checkout holds the real ``.env``, database, master key and Gmail
token at the paths ``Settings`` uses by default.
"""

import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ccas import config

PRODUCTION_APP_ROOT = config._APP_ROOT
BACKEND_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = BACKEND_ROOT.parent
_DATA_DIRS = (f"{BACKEND_ROOT}/data/", f"{_REPO_ROOT}/data/")
_ENV_FILES = {f"{BACKEND_ROOT}/.env", f"{_REPO_ROOT}/.env"}
_FILE_EVENTS = {
    "open",
    "os.chmod",
    "os.mkdir",
    "os.remove",
    "os.rename",
    "os.rmdir",
    "os.utime",
    "shutil.rmtree",
    "sqlite3.connect",
}

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC

_violations: list[str] = []


class CheckoutAccessError(PermissionError):
    """A test reached the real settings or data of the checkout."""


def _reject_checkout_access(event: str, args: tuple[object, ...]) -> None:
    if event not in _FILE_EVENTS:
        return
    # A name relative to a directory descriptor, as shutil.rmtree uses, says nothing
    # about where it is. os.* events end with that descriptor, -1 when there is none.
    # An os.open event has neither mode nor descriptor: take a relative name for one
    # below a descriptor only when it cannot change the file.
    if event == "open":
        _, mode, flags = args
        relative_to_cwd = mode is not None or bool(
            isinstance(flags, int) and flags & _WRITE_FLAGS
        )
    elif event == "sqlite3.connect":
        relative_to_cwd = True
    else:
        relative_to_cwd = args[-1] in (-1, None)
    for arg in args[:2]:
        if not isinstance(arg, (str, bytes, os.PathLike)):
            continue
        if not relative_to_cwd and not os.path.isabs(arg):
            continue
        path = os.path.abspath(os.fsdecode(arg))
        if path in _ENV_FILES or f"{path}/".startswith(_DATA_DIRS):
            message = (
                f"{event} on {path}: tests must not use the checkout's own data. "
                "Pass a tmp_path, or build settings with "
                "tests.conftest.build_test_settings()."
            )
            _violations.append(message)
            raise CheckoutAccessError(message)


def install() -> None:
    """Point default settings at a temporary root and guard the real one."""
    root = Path(tempfile.mkdtemp(prefix="ccas-test-root-")).resolve()
    config._APP_ROOT = root / "backend"  # its parent holds config/, as in the repo
    config.Settings.model_config["env_file"] = None
    # Child processes that inherit the environment are outside this guard.
    os.environ.setdefault("GMAIL_TOKEN_PATH", str(root / "token.json"))
    sys.addaudithook(_reject_checkout_access)


@contextmanager
def fail_on_checkout_access() -> Iterator[None]:
    """Fail even when the code under test caught ``CheckoutAccessError``."""
    _violations.clear()
    yield
    found = list(_violations)
    _violations.clear()
    assert found == [], found[0]
