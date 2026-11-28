"""Tests for connection handling, authentication and concurrency."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading

import pytest

from aioe3dc import (
    E3DCAccessDeniedError,
    E3DCAuthenticationError,
    E3DCClient,
    E3DCConnectionError,
    E3DCError,
    E3DCInvalidKeyError,
    E3DCNotAvailableError,
    E3DCNotSupportedError,
    E3DCProtocolError,
    E3DCRequestError,
    E3DCTimeoutError,
    RscpConnection,
    RscpError,
    RscpMessage,
    RscpTag,
    RscpType,
    raise_for_error,
)

from .fake_server import PASSWORD, RSCP_KEY, USERNAME, FakeE3DC


def make_connection(server: FakeE3DC, **overrides: object) -> RscpConnection:
    params: dict[str, object] = {
        "host": "127.0.0.1",
        "username": USERNAME,
        "password": PASSWORD,
        "rscp_key": RSCP_KEY,
        "port": server.port,
        "timeout": 1.0,
    }
    params.update(overrides)
    return RscpConnection(**params)  # type: ignore[arg-type]


async def test_connect_and_user_level(server: FakeE3DC) -> None:
    server.user_level = 20
    async with make_connection(server) as conn:
        assert conn.connected
        assert conn.user_level == 20
    assert not conn.connected


async def test_wrong_password(server: FakeE3DC) -> None:
    conn = make_connection(server, password="wrong")
    with pytest.raises(E3DCAuthenticationError) as exc_info:
        await conn.connect()
    assert not isinstance(exc_info.value, E3DCInvalidKeyError)
    assert not conn.connected


async def test_wrong_rscp_key(server: FakeE3DC) -> None:
    conn = make_connection(server, rscp_key="wrong-key")
    with pytest.raises(
        E3DCInvalidKeyError, match="connection closed by device"
    ) as info:
        await conn.connect()
    assert "client 127.0.0.1 -> device 127.0.0.1" in str(info.value)
    assert not conn.connected


async def test_rscp_key_too_long() -> None:
    with pytest.raises(ValueError, match="longer"):
        RscpConnection("h", "u", "p", "x" * 40)


async def test_connection_refused() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    conn = RscpConnection("127.0.0.1", "u", "p", "k", port=port, timeout=1)
    with pytest.raises(E3DCConnectionError):
        await conn.connect()


async def test_request_timeout_drops_connection(server: FakeE3DC) -> None:
    async with make_connection(server, timeout=0.3) as conn:
        server.silent = True
        with pytest.raises(E3DCTimeoutError):
            await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert not conn.connected
        # the next request uses a fresh session
        server.silent = False
        server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 42)
        answer = await conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert answer.value == 42
        assert server.connections == 2


async def test_timeout_is_builtin_timeout_error() -> None:
    assert issubclass(E3DCTimeoutError, TimeoutError)
    assert issubclass(E3DCTimeoutError, E3DCConnectionError)


async def test_reconnect_after_idle_drop(server: FakeE3DC) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 1)
    async with make_connection(server) as conn:
        await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        server.drop_all()
        await asyncio.sleep(0.05)
        answer = await conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert answer.value == 1
        assert server.connections == 2


async def test_retry_once_on_reused_session(server: FakeE3DC) -> None:
    """A session that dies without any answer byte is re-opened once."""
    conn = make_connection(server)
    await conn.connect()
    server.close_next_request = True
    answer = await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
    assert answer[0].error is RscpError.RSCP_ERR_NOT_AVAILABLE
    assert server.connections == 2
    await conn.close()


async def test_fresh_session_failure_is_not_retried(server: FakeE3DC) -> None:
    """If a brand new session dies, the error surfaces instead of looping."""
    conn = make_connection(server)
    server.close_next_request = True
    with pytest.raises(E3DCConnectionError):
        await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
    assert server.connections == 1
    assert not conn.connected
    await conn.close()


async def test_concurrent_requests_are_serialized(server: FakeE3DC) -> None:
    def echo(request: RscpMessage) -> RscpMessage:
        index = request.find_int(RscpTag.PM_INDEX)
        return RscpMessage.container(
            RscpTag.PM_DATA, RscpMessage(RscpTag.PM_INDEX, RscpType.Uint16, index)
        )

    server.on(RscpTag.PM_REQ_DATA, echo)
    server.response_delay = 0.001
    async with make_connection(server) as conn:

        async def ask(index: int) -> int | None:
            answer = await conn.request_one(
                RscpMessage.container(
                    RscpTag.PM_REQ_DATA,
                    RscpMessage(RscpTag.PM_INDEX, RscpType.Uint16, index),
                )
            )
            return answer.find_int(RscpTag.PM_INDEX)

        results = await asyncio.gather(*(ask(i) for i in range(100)))
    assert results == list(range(100))
    assert server.connections == 1


async def test_cancellation_resets_session(server: FakeE3DC) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 7)
    async with make_connection(server) as conn:
        server.response_delay = 0.5
        task = asyncio.create_task(
            conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not conn.connected
        server.response_delay = 0
        answer = await conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert answer.value == 7


async def test_multiple_items_in_one_frame(server: FakeE3DC) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 1)
    server.value(RscpTag.EMS_REQ_POWER_BAT, RscpType.Int32, 2)
    async with make_connection(server) as conn:
        answers = await conn.request(
            RscpMessage.request(RscpTag.EMS_REQ_POWER_PV),
            RscpMessage.request(RscpTag.EMS_REQ_POWER_BAT),
            RscpMessage.request(RscpTag.EMS_REQ_POWER_HOME),
        )
    assert [a.value for a in answers] == [1, 2, RscpError.RSCP_ERR_NOT_AVAILABLE]
    assert len(server.received) == 3


async def test_request_requires_messages(server: FakeE3DC) -> None:
    conn = make_connection(server)
    with pytest.raises(ValueError, match="at least one"):
        await conn.request()


def test_raise_for_error_mapping() -> None:
    ok = RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Int32, 1)
    assert raise_for_error(ok) is ok
    cases = {
        RscpError.RSCP_ERR_NOT_AVAILABLE: E3DCNotAvailableError,
        RscpError.RSCP_ERR_NOT_HANDLED: E3DCNotSupportedError,
        RscpError.RSCP_ERR_UNKNOWN_TAG: E3DCNotSupportedError,
        RscpError.RSCP_ERR_ACCESS_DENIED: E3DCAccessDeniedError,
        RscpError.RSCP_ERR_FORMAT: E3DCRequestError,
    }
    for code, exc in cases.items():
        with pytest.raises(exc) as info:
            raise_for_error(RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Error, code))
        assert info.value.tag is RscpTag.EMS_POWER_PV
        assert info.value.error is code
        assert "EMS_POWER_PV" in str(info.value)


async def test_bound_to_event_loop(server: FakeE3DC) -> None:
    conn = make_connection(server)
    await conn.connect()
    errors: list[BaseException] = []

    def other_thread() -> None:
        try:
            asyncio.run(conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV)))
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    thread = threading.Thread(target=other_thread)
    thread.start()
    await asyncio.to_thread(thread.join)
    assert len(errors) == 1
    assert isinstance(errors[0], E3DCError)
    assert "run_coroutine_threadsafe" in str(errors[0])

    # the supported way to call from another thread
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 5)
    loop = asyncio.get_running_loop()

    def via_threadsafe() -> int:
        future = asyncio.run_coroutine_threadsafe(
            conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV)), loop
        )
        value = future.result(timeout=5).value
        assert isinstance(value, int)
        return value

    assert await asyncio.to_thread(via_threadsafe) == 5
    await conn.close()


async def test_moves_to_new_loop_after_close(server: FakeE3DC) -> None:
    """A closed connection can be used again from a fresh asyncio.run()."""
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 7)
    conn = make_connection(server)
    await conn.connect()
    await conn.close()

    async def use() -> object:
        try:
            answer = await conn.request_one(
                RscpMessage.request(RscpTag.EMS_REQ_POWER_PV)
            )
            return answer.value
        finally:
            await conn.close()

    assert await asyncio.to_thread(asyncio.run, use()) == 7
    # and back again on the original loop
    assert (
        await conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
    ).value == 7
    await conn.close()


async def test_repr_has_no_secrets(server: FakeE3DC) -> None:
    conn = make_connection(server)
    client = E3DCClient("127.0.0.1", USERNAME, PASSWORD, RSCP_KEY, port=server.port)
    for text in (repr(conn), repr(client)):
        assert PASSWORD not in text
        assert RSCP_KEY not in text


@pytest.mark.parametrize(
    "answer",
    [
        RscpMessage(
            RscpTag.RSCP_AUTHENTICATION,
            RscpType.Error,
            RscpError.RSCP_ERR_ACCESS_DENIED,
        ),
        RscpMessage(
            RscpTag.RSCP_REQ_AUTHENTICATION,
            RscpType.Error,
            RscpError.RSCP_ERR_ACCESS_DENIED,
        ),
    ],
)
async def test_login_rejected_with_error_item(
    server: FakeE3DC, answer: RscpMessage
) -> None:
    server.auth_answer = answer
    with pytest.raises(E3DCAuthenticationError, match="ACCESS_DENIED"):
        await make_connection(server).connect()


async def test_unexpected_login_answer(server: FakeE3DC) -> None:
    server.auth_answer = RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Int32, 1)
    with pytest.raises(E3DCProtocolError):
        await make_connection(server).connect()


async def test_more_than_one_answer_frame(server: FakeE3DC) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 1)
    async with make_connection(server) as conn:
        server.extra_frame = True
        with pytest.raises(E3DCProtocolError, match="more data"):
            await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert not conn.connected


async def test_debug_log_never_contains_secrets(
    server: FakeE3DC, caplog: pytest.LogCaptureFixture
) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 1)
    caplog.set_level(logging.DEBUG, logger="aioe3dc")
    async with make_connection(server) as conn:
        await conn.request(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
    assert "EMS_REQ_POWER_PV" in caplog.text
    assert "EMS_POWER_PV" in caplog.text
    assert PASSWORD not in caplog.text
    assert RSCP_KEY not in caplog.text


async def test_login_drop_after_key_worked_is_connection_error(
    server: FakeE3DC,
) -> None:
    """A device that is rebooting or full must not trigger a reauth."""
    conn = make_connection(server)
    await conn.connect()
    await conn.close()
    server.rscp_key = "changed"  # device now drops every login
    for _ in range(2):
        with pytest.raises(E3DCConnectionError) as info:
            await conn.connect()
        assert not isinstance(info.value, E3DCAuthenticationError)
    # the third drop in a row points to a really changed key
    with pytest.raises(E3DCInvalidKeyError):
        await conn.connect()
    # a successful login resets the counter
    server.rscp_key = RSCP_KEY
    await conn.connect()
    await conn.close()


async def test_reset_on_stale_session_is_retried(
    server: FakeE3DC, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.value(RscpTag.EMS_REQ_POWER_PV, RscpType.Int32, 9)
    async with make_connection(server) as conn:
        reader = conn._reader
        assert reader is not None

        async def reset(_n: int = -1) -> bytes:
            raise ConnectionResetError("reset by peer")

        monkeypatch.setattr(reader, "read", reset)
        answer = await conn.request_one(RscpMessage.request(RscpTag.EMS_REQ_POWER_PV))
        assert answer.value == 9
        assert server.connections == 2
