"""Child process entry point for :func:`ccas.shared.isolated.run_isolated`."""

from __future__ import annotations

import copy
import logging
import os
import pickle
import signal
from typing import override

from ccas.shared.isolated import FRAME_HEADER


def _send(reply: int, kind: str, value: object) -> None:
    message = pickle.dumps((kind, value))
    pending = memoryview(FRAME_HEADER.pack(len(message)) + message)
    while pending:
        pending = pending[os.write(reply, pending) :]


class _PipeHandler(logging.Handler):
    """Send records to the parent, which owns the real handlers and redaction."""

    def __init__(self, reply: int) -> None:
        super().__init__()
        self._reply = reply

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            # Arguments and tracebacks may not be picklable; their text is.
            sent = copy.copy(record)
            sent.msg, sent.args = record.getMessage(), None
            if record.exc_info:
                sent.exc_text = logging.Formatter().formatException(record.exc_info)
                sent.exc_info = None
            _send(self._reply, "log", sent)
        except Exception:  # noqa: BLE001 -- logging must not fail the call
            self.handleError(record)


def _start_watcher(reply: int) -> int:
    """Fork a process that kills this group once the parent closes stdin.

    A thread could not do this: a regex that backtracks forever holds the GIL.
    """
    pid = os.fork()
    if pid != 0:
        return pid
    os.close(reply)  # or the parent would not see end-of-file if the call dies
    os.read(0, 1)
    os.killpg(0, signal.SIGKILL)
    os._exit(1)


def _stop_watcher(pid: int) -> None:
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)


def _sendable(exc: Exception) -> bool:
    """Whether ``exc`` survives pickling with its type and message intact."""
    try:
        copied = pickle.loads(pickle.dumps(exc))
    except Exception:  # noqa: BLE001 -- third-party exceptions fail in many ways
        return False
    return type(copied) is type(exc) and str(copied) == str(exc)


def _run(call: bytes, reply: int) -> tuple[str, object]:
    try:
        levels, (func, args, kwargs) = pickle.loads(call)
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
        logging.getLogger().addHandler(_PipeHandler(reply))
        result = func(*args, **kwargs)
        pickle.dumps(result)
        return "result", result
    except Exception as exc:  # noqa: BLE001 -- the parent raises it to the caller
        if _sendable(exc):
            return "exception", exc
        return "exception_type", type(exc).__name__


def main() -> None:
    # Keep the reply pipe private: anything printed goes to stderr instead.
    reply = os.dup(1)
    os.dup2(2, 1)
    with os.fdopen(0, "rb", closefd=False) as stdin:
        (size,) = FRAME_HEADER.unpack(stdin.read(FRAME_HEADER.size))
        call = stdin.read(size)
    watcher = _start_watcher(reply)
    outcome = _run(call, reply)
    # Reap the watcher before replying: the parent kills this group at once.
    _stop_watcher(watcher)
    _send(reply, *outcome)
    os._exit(0)


if __name__ == "__main__":
    main()
