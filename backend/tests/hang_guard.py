"""The one limit for "give up, this test hangs" waits.

A wait that succeeds returns at once, so a long limit costs nothing. A short one
turns a busy machine into a test failure.
"""

import asyncio
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

HANG_GUARD_SECONDS = 60.0


def wait_until(condition: Callable[[], bool], what: str) -> None:
    """Block until ``condition()`` is true; fail naming ``what`` if it never is."""
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not condition():
        assert time.monotonic() < deadline, (
            f"{what}: not within {HANG_GUARD_SECONDS:.0f} seconds"
        )
        time.sleep(0.05)


async def time_out_once_started(call: Coroutine[Any, Any, Any], started: Path) -> Any:
    """Await ``call``, but time it out as soon as it has created ``started``.

    A short limit from the beginning would also cover the start of the child
    process, which a busy machine can make longer than the limit.
    """
    task = asyncio.create_task(call)
    await asyncio.to_thread(
        wait_until,
        lambda: started.exists() or task.done(),
        "start of the hanging call",
    )
    return await asyncio.wait_for(task, timeout=0.05)
