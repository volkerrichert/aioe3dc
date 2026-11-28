"""Shared fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from aioe3dc import E3DCClient

from .fake_server import PASSWORD, RSCP_KEY, USERNAME, FakeE3DC


@pytest.fixture
async def server() -> AsyncIterator[FakeE3DC]:
    """Start a fake E3/DC."""
    fake = FakeE3DC()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def client(server: FakeE3DC) -> AsyncIterator[E3DCClient]:
    """Return a client connected to the fake E3/DC."""
    e3dc = E3DCClient(
        "127.0.0.1",
        USERNAME,
        PASSWORD,
        RSCP_KEY,
        port=server.port,
        timeout=2,
    )
    yield e3dc
    await e3dc.close()
