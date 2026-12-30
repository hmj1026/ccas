"""Keep tests away from the Redis server that a local CCAS stack uses.

A running stack publishes its Redis at ``localhost:6379``, which is also the
default ``redis_url``. Tests that reached it wrote to the live instance and
failed, because the shared client outlives the event loop of one test.

Connecting fails here as it does in CI, where no Redis runs, so code that
tolerates an unavailable Redis behaves the same on every machine. Child
processes that a test starts are outside this guard.
"""

import redis.asyncio.connection as async_connection
import redis.connection as sync_connection
from redis.exceptions import ConnectionError as RedisConnectionError

_MESSAGE = "tests must not connect to a real Redis; pass a fakeredis client instead"


def _refuse(_self: object) -> None:
    raise RedisConnectionError(_MESSAGE)


async def _refuse_async(_self: object) -> None:
    raise RedisConnectionError(_MESSAGE)


def install() -> None:
    """Refuse every connection that redis-py would open. fakeredis opens none."""
    for name in ("Connection", "SSLConnection", "UnixDomainSocketConnection"):
        # Fail here, not silently, when a redis-py upgrade moves these methods.
        for module, refuse in (
            (sync_connection, _refuse),
            (async_connection, _refuse_async),
        ):
            connection = getattr(module, name)
            assert callable(connection._connect)
            connection._connect = refuse
