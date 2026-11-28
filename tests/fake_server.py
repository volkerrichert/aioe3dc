"""A minimal in-process RSCP server emulating an E3/DC system for tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from aioe3dc.exceptions import E3DCProtocolError
from aioe3dc.rscp import (
    FrameReader,
    RscpCipher,
    RscpError,
    RscpMessage,
    RscpTag,
    RscpType,
    encode_frame,
    response_tag,
)

type Handler = Callable[[RscpMessage], RscpMessage | None]

USERNAME = "user@example.com"
PASSWORD = "secret"
RSCP_KEY = "rscp-key"


def error(tag: RscpTag | int, code: RscpError) -> RscpMessage:
    """Build an error answer item."""
    return RscpMessage(tag, RscpType.Error, code)


@dataclass
class FakeE3DC:
    """Emulates the RSCP endpoint of an E3/DC system.

    ``handlers`` map a request tag to a callable producing the answer item.
    Requests without handler are answered with ``RSCP_ERR_NOT_AVAILABLE``.
    """

    rscp_key: str = RSCP_KEY
    username: str = USERNAME
    password: str = PASSWORD
    user_level: int = 10
    port: int = 0
    handlers: dict[RscpTag | int, Handler] = field(default_factory=dict)
    response_delay: float = 0.0
    received: list[RscpMessage] = field(default_factory=list)
    connections: int = 0
    # behaviour switches used by individual tests
    close_next_request: bool = False
    auth_answer: RscpMessage | None = None
    extra_frame: bool = False
    silent: bool = False
    _server: asyncio.Server | None = None
    _writers: set[asyncio.StreamWriter] = field(default_factory=set)

    async def start(self) -> int:
        """Start listening on a random port and return it."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        """Stop the server and drop all clients."""
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def drop_all(self) -> None:
        """Close all client connections (simulates the idle timeout)."""
        for writer in list(self._writers):
            writer.close()

    def on(self, tag: RscpTag, value: RscpMessage | Handler) -> None:
        """Register a static answer or a handler for ``tag``."""
        if isinstance(value, RscpMessage):
            answer = value

            def static(_request: RscpMessage) -> RscpMessage:
                return answer

            self.handlers[tag] = static
        else:
            self.handlers[tag] = value

    def value(self, tag: RscpTag, rtype: RscpType, value: object) -> None:
        """Answer the request ``tag`` with a plain value of the response tag."""
        answer = RscpMessage(response_tag(tag), rtype, value)  # type: ignore[arg-type]
        self.on(tag, answer)

    # ------------------------------------------------------------------ internals

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        self._writers.add(writer)
        cipher = RscpCipher(self.rscp_key)
        frames = FrameReader()
        authenticated = False
        try:
            while chunk := await reader.read(65536):
                try:
                    decoded = frames.feed(cipher.decrypt(chunk))
                except E3DCProtocolError:
                    return  # like the real device: drop undecryptable sessions
                for items in decoded:
                    is_login = items[0].tag == RscpTag.RSCP_REQ_AUTHENTICATION
                    if self.close_next_request and not is_login:
                        self.close_next_request = False
                        return
                    if self.silent:
                        continue
                    answers: list[RscpMessage] = []
                    for item in items:
                        if item.tag == RscpTag.RSCP_REQ_AUTHENTICATION:
                            ok = (
                                item.find_str(RscpTag.RSCP_AUTHENTICATION_USER)
                                == self.username
                                and item.find_str(RscpTag.RSCP_AUTHENTICATION_PASSWORD)
                                == self.password
                            )
                            authenticated = ok
                            answers.append(
                                self.auth_answer
                                or RscpMessage(
                                    RscpTag.RSCP_AUTHENTICATION,
                                    RscpType.UChar8,
                                    self.user_level if ok else 0,
                                )
                            )
                            continue
                        self.received.append(item)
                        if not authenticated:
                            answers.append(
                                error(item.tag, RscpError.RSCP_ERR_ACCESS_DENIED)
                            )
                            continue
                        handler = self.handlers.get(item.tag)
                        answer = handler(item) if handler else None
                        answers.append(
                            answer
                            if answer is not None
                            else error(
                                response_tag(item.tag),
                                RscpError.RSCP_ERR_NOT_AVAILABLE,
                            )
                        )
                    if self.response_delay:
                        await asyncio.sleep(self.response_delay)
                    payload = encode_frame(answers)
                    if self.extra_frame and not is_login:
                        payload += payload  # protocol violation: two frames
                    writer.write(cipher.encrypt(payload))
                    await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
