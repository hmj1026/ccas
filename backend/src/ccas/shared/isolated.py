"""Run one blocking call in a child process that can be killed.

``asyncio.wait_for(asyncio.to_thread(...))`` only stops waiting: the thread runs
until pdfplumber, pikepdf or tesseract returns. ``run_isolated`` has the same
call shape, but cancelling it kills the work.

The call and its result cross pipes, so a PDF or password never reaches the
command line, the environment, or a temporary file. This bounds time; it is not
a sandbox, and the parent trusts what the child sends back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import pickle
import signal
import struct
import sys
from collections.abc import Callable
from typing import cast

FRAME_HEADER = struct.Struct(">Q")
"""Length prefix of every pickled message, in both directions."""


class IsolatedCallError(RuntimeError):
    """The child died, or raised an exception that cannot be sent back.

    The message names an exit code or exception type only, never its text.
    """


async def run_isolated[**P, T](
    func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Return ``func(*args, **kwargs)`` as run by a new child process.

    ``func``, its arguments and its result must be picklable, and the child must
    be able to import them. Log records from the child go to this process's
    handlers. When this coroutine ends for any reason, including cancellation,
    the child and every process it started are killed.
    """
    call = pickle.dumps((_configured_log_levels(), (func, args, kwargs)))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-P",
        "-m",
        "ccas.shared.isolated_child",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        process_group=0,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    try:
        # A child that dies early is reported by the read below.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(FRAME_HEADER.pack(len(call)) + call)
            await process.stdin.drain()
        # stdin stays open: the child's process group kills itself when it
        # closes, so the work cannot outlive a worker that was itself killed.
        while True:
            kind, value = await _read_message(process.stdout)
            if kind == "log":
                _forward_log(cast(logging.LogRecord, value))
            elif kind == "result":
                return cast(T, value)
            elif kind == "exception":
                raise cast(Exception, value)
            else:
                raise IsolatedCallError(f"isolated call raised {value}")
    except asyncio.IncompleteReadError:
        code = await process.wait()
        raise IsolatedCallError(f"isolated call exited with code {code}") from None
    finally:
        # macOS reports a group that holds only zombies as PermissionError.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.stdin.close()
        await process.wait()


async def _read_message(stream: asyncio.StreamReader) -> tuple[str, object]:
    header = await stream.readexactly(FRAME_HEADER.size)
    (size,) = FRAME_HEADER.unpack(header)
    return pickle.loads(await stream.readexactly(size))


def _configured_log_levels() -> dict[str, int]:
    """Levels set on the root logger ("") and on any named logger."""
    levels = {
        name: logger.level
        # A copy: another thread may create a logger during the iteration.
        for name, logger in logging.root.manager.loggerDict.copy().items()
        if isinstance(logger, logging.Logger) and logger.level != logging.NOTSET
    }
    return {"": logging.root.level, **levels}


def _forward_log(record: logging.LogRecord) -> None:
    logger = logging.getLogger(record.name)
    if logger.isEnabledFor(record.levelno):
        logger.handle(record)
