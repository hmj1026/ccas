"""The one limit for "give up, this test hangs" waits.

A wait that succeeds returns at once, so a long limit costs nothing. A short one
turns a busy machine into a test failure.
"""

import time
from collections.abc import Callable

HANG_GUARD_SECONDS = 60.0


def wait_until(condition: Callable[[], bool], what: str) -> None:
    """Block until ``condition()`` is true; fail naming ``what`` if it never is."""
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not condition():
        assert time.monotonic() < deadline, (
            f"{what}: not within {HANG_GUARD_SECONDS:.0f} seconds"
        )
        time.sleep(0.05)
