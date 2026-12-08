"""Tests for the local guard against requests that can damage the device (#5)."""

from __future__ import annotations

import pytest

from aioe3dc import (
    UNSAFE_REQUEST_TAGS,
    E3DCClient,
    E3DCError,
    E3DCUnsafeRequestError,
    RscpConnection,
    RscpError,
    RscpMessage,
    RscpTag,
    RscpType,
    is_unsafe_tag,
)

from .fake_server import PASSWORD, RSCP_KEY, USERNAME, FakeE3DC

UNKNOWN_BASE_TAG = 0x00000016  # base group, not in RscpTag
UNKNOWN_EMS_TAG = 0x01FFFFF0  # EMS group, not in RscpTag


def make_connection(server: FakeE3DC, *, allow: bool = False) -> RscpConnection:
    return RscpConnection(
        "127.0.0.1",
        USERNAME,
        PASSWORD,
        RSCP_KEY,
        port=server.port,
        timeout=1.0,
        allow_unsafe_requests=allow,
    )


def test_wipe_tag_is_known_and_unsafe() -> None:
    assert int(RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD) == 0x00000014
    assert int(RscpTag.RSCP_WIPE_RSCP_PASSWORD) == 0x00800014
    assert RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD in UNSAFE_REQUEST_TAGS
    assert is_unsafe_tag(0x00000014)


@pytest.mark.parametrize(
    ("tag", "unsafe"),
    [
        (UNKNOWN_BASE_TAG, True),
        (0x00800016, True),  # unknown response tag of the base group
        (RscpTag.RSCP_REQ_USER_LEVEL, False),
        (RscpTag.RSCP_REQ_AUTHENTICATION, False),
        (UNKNOWN_EMS_TAG, False),  # unknown, but outside the base group
        (RscpTag.EMS_REQ_POWER_PV, False),
    ],
)
def test_is_unsafe_tag(tag: int, unsafe: bool) -> None:
    assert is_unsafe_tag(tag) is unsafe


@pytest.mark.parametrize("tag", [RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD, UNKNOWN_BASE_TAG])
async def test_unsafe_tag_is_refused_before_connecting(
    server: FakeE3DC, tag: int
) -> None:
    conn = make_connection(server)
    with pytest.raises(E3DCUnsafeRequestError, match="allow_unsafe_requests") as err:
        await conn.request(RscpMessage.request(tag))
    assert err.value.tags == (tag,)
    assert isinstance(err.value, E3DCError)
    assert isinstance(err.value, ValueError)
    assert server.connections == 0
    assert server.received == []


async def test_whole_frame_is_refused_when_one_item_is_unsafe(
    server: FakeE3DC,
) -> None:
    async with make_connection(server) as conn:
        with pytest.raises(E3DCUnsafeRequestError):
            await conn.request(
                RscpMessage.request(RscpTag.EMS_REQ_POWER_PV),
                RscpMessage.request(RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD),
            )
    assert server.received == []


async def test_unsafe_tag_inside_container_is_refused(server: FakeE3DC) -> None:
    container = RscpMessage.container(
        RscpTag.BAT_REQ_DATA,
        RscpMessage(RscpTag.BAT_INDEX, RscpType.Uint16, 0),
        RscpMessage.request(UNKNOWN_BASE_TAG),
    )
    async with make_connection(server) as conn:
        with pytest.raises(E3DCUnsafeRequestError) as err:
            await conn.request(container)
    assert err.value.tags == (UNKNOWN_BASE_TAG,)
    assert server.received == []


async def test_client_request_value_is_guarded(server: FakeE3DC) -> None:
    client = E3DCClient(
        "127.0.0.1", USERNAME, PASSWORD, RSCP_KEY, port=server.port, timeout=1.0
    )
    with pytest.raises(E3DCUnsafeRequestError):
        await client.request_value("RSCP_REQ_WIPE_RSCP_PASSWORD")
    assert server.received == []
    await client.close()


async def test_opt_in_sends_unsafe_tags(server: FakeE3DC) -> None:
    client = E3DCClient(
        "127.0.0.1",
        USERNAME,
        PASSWORD,
        RSCP_KEY,
        port=server.port,
        timeout=1.0,
        allow_unsafe_requests=True,
    )
    async with client:
        answers = await client.request(
            RscpMessage.request(RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD),
            RscpMessage.request(UNKNOWN_BASE_TAG),
        )
    assert [a.error for a in answers] == [RscpError.RSCP_ERR_NOT_AVAILABLE] * 2
    assert [m.tag for m in server.received] == [0x00000014, UNKNOWN_BASE_TAG]


async def test_known_base_and_unknown_other_tags_are_sent(
    server: FakeE3DC,
) -> None:
    async with make_connection(server) as conn:
        await conn.request(
            RscpMessage.request(RscpTag.RSCP_REQ_USER_LEVEL),
            RscpMessage.request(UNKNOWN_EMS_TAG),
        )
    assert [m.tag for m in server.received] == [
        RscpTag.RSCP_REQ_USER_LEVEL,
        UNKNOWN_EMS_TAG,
    ]
