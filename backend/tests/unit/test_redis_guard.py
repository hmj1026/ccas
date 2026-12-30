"""The guard in ``tests/redis_guard.py`` keeps every test off a real Redis."""

import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakeredis import FakeStrictRedis
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError


@pytest.fixture(params=["tcp", "unix"])
def server(request: pytest.FixtureRequest) -> Iterator[tuple[socket.socket, str]]:
    """A listening socket that stands in for the developer's Redis, and its URL."""
    # Not tmp_path: a Unix socket path may only be about 100 characters long.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        if request.param == "tcp":
            listener = socket.create_server(("127.0.0.1", 0))
            url = f"redis://127.0.0.1:{listener.getsockname()[1]}/0"
        else:
            path = Path(folder) / "redis.sock"
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(path))
            listener.listen()
            url = f"unix://{path}"
        listener.setblocking(False)
        with listener:
            yield listener, url


def _assert_never_reached(listener: socket.socket) -> None:
    with pytest.raises(BlockingIOError):
        listener.accept()


def test_sync_client_cannot_reach_a_server(server: tuple[socket.socket, str]) -> None:
    listener, url = server
    client = Redis.from_url(url, socket_timeout=0.2)

    with pytest.raises(RedisConnectionError, match="fakeredis"):
        client.ping()

    _assert_never_reached(listener)


async def test_async_client_cannot_reach_a_server(
    server: tuple[socket.socket, str],
) -> None:
    listener, url = server
    client = AsyncRedis.from_url(url, socket_timeout=0.2)

    with pytest.raises(RedisConnectionError, match="fakeredis"):
        await client.ping()

    _assert_never_reached(listener)


def test_fakeredis_still_works() -> None:
    client = FakeStrictRedis()
    client.set("key", "value")
    assert client.get("key") == b"value"
