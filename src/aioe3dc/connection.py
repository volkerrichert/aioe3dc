"""Asynchronous RSCP connection (TCP, encrypted, authenticated)."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Final, Self

from .const import DEFAULT_PORT, DEFAULT_TIMEOUT
from .exceptions import (
    E3DCAccessDeniedError,
    E3DCAuthenticationError,
    E3DCConnectionError,
    E3DCError,
    E3DCInvalidKeyError,
    E3DCNotAvailableError,
    E3DCNotSupportedError,
    E3DCProtocolError,
    E3DCRequestError,
    E3DCTimeoutError,
    E3DCUnsafeRequestError,
)
from .rscp.cipher import RscpCipher, derive_key
from .rscp.codec import FrameReader, encode_frame
from .rscp.message import RscpMessage, find_in
from .rscp.safety import unsafe_tags
from .rscp.tags import RscpError, RscpTag, RscpType

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import TracebackType

_LOGGER = logging.getLogger(__name__)

_READ_CHUNK: Final = 64 * 1024
_KEY_DROPS_BEFORE_INVALID: Final = 3
"""Login drops in a row after which a once working RSCP key is reported invalid."""


class _ConnectionClosedError(E3DCConnectionError):
    """Peer closed or reset the connection before sending a single byte.

    The request cannot have been processed by a session that was already
    closed, which is what makes the transparent retry in ``request`` safe.
    """


def raise_for_error(message: RscpMessage) -> RscpMessage:
    """Raise the matching ``E3DCRequestError`` if ``message`` is an error item.

    Returns the message unchanged otherwise, so it can be used inline.
    """
    if not message.is_error:
        return message
    error = message.error
    if error in (RscpError.RSCP_ERR_NOT_HANDLED, RscpError.RSCP_ERR_UNKNOWN_TAG):
        raise E3DCNotSupportedError(message.tag, error)
    if error is RscpError.RSCP_ERR_NOT_AVAILABLE:
        raise E3DCNotAvailableError(message.tag, error)
    if error is RscpError.RSCP_ERR_ACCESS_DENIED:
        raise E3DCAccessDeniedError(message.tag, error)
    raise E3DCRequestError(message.tag, error)


class RscpConnection:
    """A single encrypted RSCP session with an E3/DC system.

    * All public coroutines are safe to call concurrently: requests are
      serialized with an ``asyncio.Lock`` so request and response can never be
      interleaved on the wire.
    * The connection is bound to the event loop it is used on. To use it from
      another thread, submit coroutines with
      ``asyncio.run_coroutine_threadsafe(coro, loop)``; calling it directly from
      a different loop raises ``E3DCError``. After ``close()`` it may be used
      on another loop (e.g. a second ``asyncio.run``).
    * The TCP connection is opened lazily and re-established transparently if
      the device dropped an idle connection. Any error or cancellation in the
      middle of an exchange tears the connection down, so a late response can
      never be mistaken for the answer to the next request.
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        rscp_key: str,
        *,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
        allow_unsafe_requests: bool = False,
    ) -> None:
        """Initialize the connection parameters (no I/O happens here).

        ``allow_unsafe_requests`` disables the local guard against requests
        that can damage the device configuration (see
        :mod:`aioe3dc.rscp.safety`). Only for exploring unknown tags on a
        device whose RSCP password can be set again on its display.
        """
        derive_key(rscp_key)  # validate early, raises ValueError if too long
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._rscp_key = rscp_key
        self._timeout = timeout
        self._allow_unsafe_requests = allow_unsafe_requests

        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._cipher: RscpCipher | None = None
        self._frames = FrameReader()
        self._user_level: int | None = None
        self._local_ip = "?"
        self._key_verified = False
        self._login_drops = 0

    # ------------------------------------------------------------------ properties

    @property
    def host(self) -> str:
        """Host name or IP address of the device."""
        return self._host

    @property
    def port(self) -> int:
        """TCP port of the RSCP service."""
        return self._port

    @property
    def connected(self) -> bool:
        """Return True while an authenticated session is open."""
        return self._writer is not None and not self._writer.is_closing()

    @property
    def user_level(self) -> int | None:
        """RSCP user level reported by the device at login (None if never connected)."""
        return self._user_level

    # ------------------------------------------------------------------ lifecycle

    async def connect(self) -> None:
        """Open and authenticate the session (no-op if already connected)."""
        self._check_loop()
        async with self._lock:
            if not self.connected:
                await self._connect_locked()

    async def close(self) -> None:
        """Close the session. A later request reconnects automatically."""
        self._check_loop()
        async with self._lock:
            writer = self._writer
            self._drop()
            if writer is not None:
                try:
                    async with asyncio.timeout(1):
                        await writer.wait_closed()
                except (OSError, TimeoutError):
                    pass

    async def __aenter__(self) -> Self:
        """Connect when used as async context manager."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close on exit."""
        await self.close()

    # ------------------------------------------------------------------ requests

    async def request(self, *messages: RscpMessage) -> tuple[RscpMessage, ...]:
        """Send one frame with all ``messages`` and return the answer items.

        The device answers every item of the frame in order. Per item errors
        (for example ``RSCP_ERR_NOT_AVAILABLE``) are returned as error items and
        are *not* raised; use :func:`raise_for_error` where appropriate.

        Raises:
            E3DCConnectionError: network failure or timeout.
            E3DCAuthenticationError: login failed while (re)connecting.
            E3DCProtocolError: invalid data received.
            E3DCUnsafeRequestError: a tag may damage the device (see
                :mod:`aioe3dc.rscp.safety`); nothing was sent.
        """
        if not messages:
            msg = "at least one message is required"
            raise ValueError(msg)
        if not self._allow_unsafe_requests and (unsafe := unsafe_tags(messages)):
            raise E3DCUnsafeRequestError(unsafe)
        self._check_loop()
        async with self._lock:
            reused = self.connected
            if not reused:
                await self._connect_locked()
            try:
                return await self._exchange(messages)
            except _ConnectionClosedError:
                if not reused:
                    raise
                # The device closes idle sessions; the request never reached a
                # live session, so it is safe to send it once more.
                _LOGGER.debug("%s: session was closed by device, reconnecting", self)
                await self._connect_locked()
                return await self._exchange(messages)

    async def request_one(self, message: RscpMessage) -> RscpMessage:
        """Send a single item and return its (error checked) answer."""
        response = await self.request(message)
        if len(response) != 1:
            msg = f"expected one answer item, got {len(response)}"
            raise E3DCProtocolError(msg)
        return raise_for_error(response[0])

    # ------------------------------------------------------------------ internals

    def _check_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if loop is self._loop:
            return
        if self._loop is None or (self._writer is None and not self._lock.locked()):
            # first use, or closed and idle: nothing belongs to the old loop
            # any more, so the connection may move (e.g. repeated asyncio.run)
            self._loop = loop
            self._lock = asyncio.Lock()
        else:
            msg = (
                "RscpConnection is bound to a different event loop; use "
                "asyncio.run_coroutine_threadsafe() to call it from other threads"
            )
            raise E3DCError(msg)

    def _drop(self) -> None:
        """Synchronously tear down the transport and reset session state."""
        writer = self._writer
        self._reader = None
        self._writer = None
        self._cipher = None
        self._frames.clear()
        if writer is not None:
            writer.close()

    async def _connect_locked(self) -> None:
        self._drop()
        _LOGGER.debug("%s: connecting", self)
        try:
            async with asyncio.timeout(self._timeout):
                reader, writer = await asyncio.open_connection(self._host, self._port)
        except TimeoutError as err:
            msg = f"timeout connecting to {self._host}:{self._port}"
            raise E3DCTimeoutError(msg) from err
        except OSError as err:
            msg = f"cannot connect to {self._host}:{self._port}: {err}"
            raise E3DCConnectionError(msg) from err

        self._reader, self._writer = reader, writer
        # remembered for error messages: the socket is gone once login failed
        sockname = writer.get_extra_info("sockname")
        self._local_ip = str(sockname[0]) if isinstance(sockname, tuple) else "?"
        self._cipher = RscpCipher(self._rscp_key)
        try:
            self._user_level = await self._authenticate()
        except BaseException:
            self._drop()
            raise
        _LOGGER.debug("%s: authenticated, user level %s", self, self._user_level)

    async def _authenticate(self) -> int:
        auth = RscpMessage.container(
            RscpTag.RSCP_REQ_AUTHENTICATION,
            RscpMessage(
                RscpTag.RSCP_AUTHENTICATION_USER, RscpType.CString, self._username
            ),
            RscpMessage(
                RscpTag.RSCP_AUTHENTICATION_PASSWORD, RscpType.CString, self._password
            ),
        )
        try:
            response = await self._exchange((auth,), log=False)
        except (_ConnectionClosedError, E3DCProtocolError) as err:
            # The device silently drops sessions whose data it cannot decrypt.
            # It also drops them while rebooting or when too many RSCP clients
            # are connected, so once the key has worked, a single drop is a
            # connection problem; only repeated drops point to a changed key.
            self._login_drops += 1
            _LOGGER.debug(
                "%s: login dropped (%s), drop #%d", self, err, self._login_drops
            )
            if self._key_verified and self._login_drops < _KEY_DROPS_BEFORE_INVALID:
                msg = f"device closed the session during login ({err})"
                raise E3DCConnectionError(msg) from err
            msg = (
                f"device closed the session during login ({err}, client "
                f"{self._local_ip} -> device {self._host}): RSCP key wrong, "
                "client not in the same IP subnet as the device, or too many "
                "RSCP clients connected"
            )
            raise E3DCInvalidKeyError(msg) from err
        self._login_drops = 0

        answer = find_in(response, RscpTag.RSCP_AUTHENTICATION)
        if answer is None:
            first = response[0] if response else None
            if first is not None and first.is_error:
                msg = f"login rejected: {first.error.name if first.error else '?'}"
                raise E3DCAuthenticationError(msg)
            msg = "unexpected answer to authentication request"
            raise E3DCProtocolError(msg)
        if answer.is_error:
            msg = f"login rejected: {answer.error.name if answer.error else '?'}"
            raise E3DCAuthenticationError(msg)
        level = answer.find_int(RscpTag.RSCP_AUTHENTICATION)
        # the device answered sensibly, so the RSCP key is right in any case
        self._key_verified = True
        if not level:
            msg = "invalid username or password"
            raise E3DCAuthenticationError(msg)
        return level

    async def _exchange(
        self, messages: Sequence[RscpMessage], *, log: bool = True
    ) -> tuple[RscpMessage, ...]:
        """Send one frame and wait for exactly one answer frame."""
        reader, writer, cipher = self._reader, self._writer, self._cipher
        if reader is None or writer is None or cipher is None:  # pragma: no cover
            msg = "not connected"
            raise E3DCConnectionError(msg)

        if log and _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("%s: >> %s", self, messages)

        payload = cipher.encrypt(encode_frame(messages))
        try:
            async with asyncio.timeout(self._timeout):
                try:
                    writer.write(payload)
                    await writer.drain()
                except ConnectionError as err:
                    msg = f"connection lost while sending: {err}"
                    raise _ConnectionClosedError(msg) from err
                frames = await self._read_frames(reader, cipher)
        except TimeoutError as err:
            self._drop()
            msg = f"no answer from {self._host}:{self._port} within {self._timeout}s"
            raise E3DCTimeoutError(msg) from err
        except E3DCError:
            self._drop()
            raise
        except OSError as err:
            self._drop()
            raise E3DCConnectionError(str(err) or type(err).__name__) from err
        except BaseException:
            # cancellation or anything unexpected: the stream is out of sync now
            self._drop()
            raise

        if len(frames) > 1 or self._frames.pending:
            self._drop()
            msg = "received more data than one answer frame"
            raise E3DCProtocolError(msg)

        response = frames[0]
        if log and _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("%s: << %s", self, response)
        return response

    async def _read_frames(
        self, reader: asyncio.StreamReader, cipher: RscpCipher
    ) -> list[tuple[RscpMessage, ...]]:
        """Read from the socket until at least one complete frame arrived."""
        received = 0
        while True:
            try:
                chunk = await reader.read(_READ_CHUNK)
            except ConnectionError as err:
                if received:
                    raise
                # reset before any answer byte: same as a closed idle session
                msg = f"connection reset by device: {err}"
                raise _ConnectionClosedError(msg) from err
            if not chunk:
                if received:
                    msg = "connection closed in the middle of a response"
                    raise E3DCConnectionError(msg)
                msg = "connection closed by device"
                raise _ConnectionClosedError(msg)
            received += len(chunk)
            if frames := self._frames.feed(cipher.decrypt(chunk)):
                return frames

    def __repr__(self) -> str:
        """Return a short description without secrets."""
        return f"RscpConnection({self._host}:{self._port})"
