"""``run_isolated`` against real child processes (#328)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from ccas.errors import DecryptError
from ccas.log import JsonFormatter
from ccas.shared.isolated import IsolatedCallError, run_isolated

BACKEND_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _child_can_import_this_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(BACKEND_ROOT))


def _describe(data: bytes, *, suffix: str) -> tuple[int, int, str]:
    return os.getpid(), len(data), suffix


def _print_then_return() -> str:
    print("noise on stdout")
    os.system("echo noise from a subprocess")
    return "clean"


def _raise(exc_type: type[Exception], *args: str) -> None:
    raise exc_type(*args)


def _log_with_traceback() -> None:
    logger = logging.getLogger("ccas.synthetic")
    logger.debug("hidden")
    try:
        raise ValueError("synthetic cause")
    except ValueError:
        logger.warning("page %d failed", 3, exc_info=True, extra={"pdf": "a.pdf"})


def _hang_with_grandchild(pid_file: Path) -> None:
    """Start a process, as pytesseract does, then never return."""
    child = subprocess.Popen(["sleep", "60"])
    pid_file.write_text(f"{os.getpid()} {child.pid}")
    time.sleep(60)


def _hang_holding_the_gil(pid_file: Path) -> None:
    child = subprocess.Popen(["sleep", "60"])
    pid_file.write_text(f"{os.getpid()} {child.pid}")
    re.match(r"(a+)+$", "a" * 64 + "b")


def _command_and_environment(password: str) -> tuple[str, bool]:
    """Return this process's command line and whether ``password`` is visible."""
    listing = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(os.getpid())],
        capture_output=True,
        text=True,
        check=True,
    )
    visible = listing.stdout + repr(dict(os.environ))
    return listing.stdout, password in visible


def _level_of(name: str) -> int:
    return logging.getLogger(name).level


def _is_running(pid: int) -> bool:
    listing = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    )
    state = listing.stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_for_pids(pid_file: Path) -> list[int]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if pid_file.exists() and len(pids := pid_file.read_text().split()) == 2:
            return [int(pid) for pid in pids]
        time.sleep(0.05)
    raise AssertionError("the child never started")


def _assert_all_stop(pids: list[int]) -> None:
    deadline = time.monotonic() + 5
    while any(_is_running(pid) for pid in pids):
        assert time.monotonic() < deadline, "a process is still running"
        time.sleep(0.05)


async def test_large_arguments_and_results_cross_the_boundary() -> None:
    data = b"x" * (30 * 1024 * 1024)
    pid, size, suffix = await run_isolated(_describe, data, suffix="ok")
    assert pid != os.getpid()
    assert (size, suffix) == (len(data), "ok")
    assert await run_isolated(bytes, data) == data


async def test_printed_output_does_not_corrupt_the_result() -> None:
    assert await run_isolated(_print_then_return) == "clean"


async def test_exception_keeps_its_type_and_message() -> None:
    with pytest.raises(ValueError, match="^synthetic$"):
        await run_isolated(_raise, ValueError, "synthetic")


async def test_exception_that_cannot_be_copied_is_named_without_its_text() -> None:
    """``DecryptError`` rebuilds its message, so a copy would not be the same."""
    with pytest.raises(IsolatedCallError) as caught:
        await run_isolated(_raise, DecryptError, "failed", "PRIVATE")
    assert "DecryptError" in str(caught.value)
    assert "PRIVATE" not in str(caught.value)


async def test_child_that_dies_is_an_error_not_a_hang() -> None:
    with pytest.raises(IsolatedCallError, match="code 7"):
        await run_isolated(os._exit, 7)


async def test_child_logs_reach_the_parent_handlers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO):
        await run_isolated(_log_with_traceback)
    (record,) = [r for r in caplog.records if r.name == "ccas.synthetic"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "page 3 failed"
    assert "ValueError: synthetic cause" in (record.exc_text or "")
    exported = json.loads(JsonFormatter().format(record))
    assert "ValueError: synthetic cause" in exported["exception"]
    assert record.__dict__["pdf"] == "a.pdf"


async def test_child_uses_the_parent_level_of_each_logger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger="ccas.synthetic"):
        await run_isolated(_log_with_traceback)
        assert await run_isolated(_level_of, "ccas.synthetic") == logging.ERROR
    assert not [r for r in caplog.records if r.name == "ccas.synthetic"]


@pytest.mark.parametrize("hang", [_hang_with_grandchild, _hang_holding_the_gil])
async def test_timeout_kills_the_child_and_its_subprocesses(
    tmp_path: Path, hang: Callable[[Path], None]
) -> None:
    pid_file = tmp_path / "pids"
    call = asyncio.create_task(run_isolated(hang, pid_file))
    pids = await asyncio.to_thread(_wait_for_pids, pid_file)
    assert all(_is_running(pid) for pid in pids)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(call, timeout=0.01)

    _assert_all_stop(pids)


@pytest.mark.parametrize("hang", ["_hang_with_grandchild", "_hang_holding_the_gil"])
def test_child_stops_when_the_parent_is_killed(tmp_path: Path, hang: str) -> None:
    """RQ kills a worker with SIGKILL, so no cleanup code runs in the parent."""
    pid_file = tmp_path / "pids"
    parent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import asyncio, sys; from pathlib import Path\n"
            "from ccas.shared.isolated import run_isolated\n"
            "from tests.unit.shared import test_isolated\n"
            "hang = getattr(test_isolated, sys.argv[2])\n"
            "asyncio.run(run_isolated(hang, Path(sys.argv[1])))",
            str(pid_file),
            hang,
        ]
    )
    try:
        pids = _wait_for_pids(pid_file)
    finally:
        parent.send_signal(signal.SIGKILL)
        parent.wait()

    _assert_all_stop(pids)


async def test_arguments_stay_out_of_the_command_line_and_environment() -> None:
    command, leaked = await run_isolated(_command_and_environment, "SYNTHETIC-PW")
    assert "ccas.shared.isolated_child" in command
    assert not leaked
