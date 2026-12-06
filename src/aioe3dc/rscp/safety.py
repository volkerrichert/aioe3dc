"""Requests that must not be sent without explicit opt-in (no I/O).

The RSCP base group (tags ``0x00xxxxxx``) handles authentication and
encryption. A value-less request to the undocumented tag ``0x00000014`` wipes
the device's RSCP password (issue #5): the running session keeps working, but
every later login fails until the device is rebooted and the RSCP password is
set again on its display. A request without value is therefore not harmless
per se.

:class:`~aioe3dc.RscpConnection` refuses to send

* every tag in :data:`UNSAFE_REQUEST_TAGS`, and
* every tag of the base group that is not part of :class:`RscpTag`,

unless it was created with ``allow_unsafe_requests=True``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from .tags import RscpTag

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .message import RscpMessage

BASE_GROUP: Final = 0x00
"""Namespace byte of the RSCP base group (authentication, encryption)."""

UNSAFE_REQUEST_TAGS: Final[frozenset[RscpTag]] = frozenset(
    {RscpTag.RSCP_REQ_WIPE_RSCP_PASSWORD}
)
"""Known tags that change the device configuration although sent without value."""

_KNOWN: Final = frozenset(int(tag) for tag in RscpTag)


def is_unsafe_tag(tag: RscpTag | int) -> bool:
    """Return True if ``tag`` must not be sent without explicit opt-in."""
    tag = int(tag)
    if tag in UNSAFE_REQUEST_TAGS:
        return True
    return tag >> 24 == BASE_GROUP and tag not in _KNOWN


def unsafe_tags(messages: Iterable[RscpMessage]) -> list[RscpTag | int]:
    """Return the unsafe tags in ``messages``, searching containers recursively."""
    found: list[RscpTag | int] = []
    for message in messages:
        if is_unsafe_tag(message.tag):
            found.append(message.tag)
        found.extend(unsafe_tags(message.children))
    return found
