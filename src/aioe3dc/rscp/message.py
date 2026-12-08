"""Typed representation of RSCP data items."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Final

from .tags import RscpError, RscpTag, RscpType

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

RESPONSE_FLAG: Final = 0x00800000
"""Bit that is set in the tag of a response to the matching request tag."""

type RscpValue = (
    bool
    | int
    | float
    | str
    | bytes
    | datetime
    | RscpError
    | tuple[RscpMessage, ...]
    | None
)
"""Python representation of an RSCP value.

=================  ====================================
RSCP type          Python type
=================  ====================================
NoneType           ``None``
Bool               ``bool``
(U)Char8..Uint64   ``int``
Float32, Double64  ``float``
CString            ``str``
Bitfield,          ``bytes``
ByteArray
Timestamp          timezone aware ``datetime`` (UTC)
Container          ``tuple[RscpMessage, ...]``
Error              ``RscpError``
=================  ====================================
"""


def to_tag(tag: RscpTag | int | str) -> RscpTag | int:
    """Normalize a tag given as enum, raw integer or name.

    Unknown integer tags are kept as ``int`` so that data from newer firmware
    can still be decoded.
    """
    if isinstance(tag, RscpTag):
        return tag
    if isinstance(tag, str):
        return RscpTag[tag]
    try:
        return RscpTag(tag)
    except ValueError:
        return tag


def response_tag(tag: RscpTag | int) -> RscpTag | int:
    """Return the tag the device uses to answer the given request tag."""
    return to_tag(int(tag) | RESPONSE_FLAG)


def _tag_name(tag: RscpTag | int) -> str:
    return tag.name if isinstance(tag, RscpTag) else f"0x{tag:08X}"


@dataclass(frozen=True, slots=True)
class RscpMessage:
    """A single RSCP data item (tag, type, value).

    Containers hold their children as a tuple of ``RscpMessage`` in ``value``.
    Instances are immutable and hashable, so they can be shared freely between
    tasks and threads.
    """

    tag: RscpTag | int
    type: RscpType
    value: RscpValue = field(default=None)

    # ------------------------------------------------------------------ builders

    @classmethod
    def request(cls, tag: RscpTag | int) -> RscpMessage:
        """Build a value-less request item (``RscpType.NoneType``)."""
        return cls(tag, RscpType.NoneType, None)

    @classmethod
    def container(cls, tag: RscpTag | int, *children: RscpMessage) -> RscpMessage:
        """Build a container item."""
        return cls(tag, RscpType.Container, tuple(children))

    # ------------------------------------------------------------------ inspection

    @property
    def is_error(self) -> bool:
        """Return True if the device answered this item with an error."""
        return self.type is RscpType.Error

    @property
    def error(self) -> RscpError | None:
        """Return the error code if this item is an error item."""
        return self.value if isinstance(self.value, RscpError) else None

    @property
    def children(self) -> tuple[RscpMessage, ...]:
        """Return the children of a container, or an empty tuple."""
        return self.value if isinstance(self.value, tuple) else ()

    def iter_children(self, tag: RscpTag | int) -> Iterator[RscpMessage]:
        """Yield the direct children with the given tag."""
        for child in self.children:
            if child.tag == tag:
                yield child

    def child(self, tag: RscpTag | int) -> RscpMessage | None:
        """Return the first direct child with the given tag."""
        return next(self.iter_children(tag), None)

    def find(self, tag: RscpTag | int) -> RscpMessage | None:
        """Depth-first search for ``tag``, including this item itself."""
        if self.tag == tag:
            return self
        for child in self.children:
            if (found := child.find(tag)) is not None:
                return found
        return None

    def find_value(self, tag: RscpTag | int) -> RscpValue:
        """Return the value of the first item with ``tag`` (or None).

        Error items yield ``None`` as well, so callers get ``None`` for every
        value the device could not deliver.
        """
        found = self.find(tag)
        if found is None or found.is_error:
            return None
        return found.value

    # Typed accessors: they return None if the item is missing, an error or of
    # an unexpected type. This keeps the model parsing free of isinstance noise.

    def as_int(self) -> int | None:
        """Return this item's value as int (bools are converted)."""
        return _as_int(None if self.is_error else self.value)

    def as_float(self) -> float | None:
        """Return this item's numeric value as float."""
        return _as_float(None if self.is_error else self.value)

    def as_bool(self) -> bool | None:
        """Return this item's value as bool (numbers are converted)."""
        return _as_bool(None if self.is_error else self.value)

    def as_str(self) -> str | None:
        """Return this item's string value."""
        return self.value if isinstance(self.value, str) else None

    def as_bytes(self) -> bytes | None:
        """Return this item's ByteArray / Bitfield value."""
        return self.value if isinstance(self.value, bytes) else None

    def as_datetime(self) -> datetime | None:
        """Return this item's Timestamp value."""
        return self.value if isinstance(self.value, datetime) else None

    def find_int(self, tag: RscpTag | int) -> int | None:
        """Return an integer value (bools are converted)."""
        return _as_int(self.find_value(tag))

    def find_float(self, tag: RscpTag | int) -> float | None:
        """Return a numeric value as float."""
        return _as_float(self.find_value(tag))

    def find_bool(self, tag: RscpTag | int) -> bool | None:
        """Return a boolean value (numeric values are converted)."""
        return _as_bool(self.find_value(tag))

    def find_str(self, tag: RscpTag | int) -> str | None:
        """Return a string value."""
        value = self.find_value(tag)
        return value if isinstance(value, str) else None

    def find_bytes(self, tag: RscpTag | int) -> bytes | None:
        """Return a ByteArray / Bitfield value."""
        value = self.find_value(tag)
        return value if isinstance(value, bytes) else None

    def find_datetime(self, tag: RscpTag | int) -> datetime | None:
        """Return a Timestamp value."""
        value = self.find_value(tag)
        return value if isinstance(value, datetime) else None

    # ------------------------------------------------------------------ misc

    def to_dict(self) -> dict[str, object]:
        """Return a JSON friendly representation (useful for diagnostics)."""
        value: object
        if isinstance(self.value, tuple):
            value = [child.to_dict() for child in self.value]
        elif isinstance(self.value, bytes):
            value = self.value.hex()
        elif isinstance(self.value, datetime):
            value = self.value.isoformat()
        elif isinstance(self.value, RscpError):
            value = self.value.name
        else:
            value = self.value
        return {"tag": _tag_name(self.tag), "type": self.type.name, "value": value}

    def __repr__(self) -> str:
        """Return a compact, readable representation."""
        return f"RscpMessage({_tag_name(self.tag)}, {self.type.name}, {self.value!r})"


def find_in(messages: Sequence[RscpMessage], tag: RscpTag | int) -> RscpMessage | None:
    """Search a list of top-level items (e.g. a response frame) for ``tag``."""
    for message in messages:
        if (found := message.find(tag)) is not None:
            return found
    return None


def pair_answers(
    requests: Sequence[RscpMessage], answers: Sequence[RscpMessage]
) -> dict[RscpTag | int, RscpMessage]:
    """Map each request tag to the device's answer item.

    Answers are matched by the numeric response tag (request tag with the
    response bit set). If that fails and the device answered every item, the
    answer at the same position is used. This deliberately does not depend on
    tag *names*: the tag table published by E3/DC contains a few response tags
    whose names do not match their request (e.g. ``EMS_REQ_SYS_STATUS`` is
    answered by the tag named ``EMS_GET_SYS_SPECS``).
    """
    by_tag: dict[int, RscpMessage] = {}
    for item in answers:
        by_tag.setdefault(int(item.tag), item)
    positional = len(answers) == len(requests)
    result: dict[RscpTag | int, RscpMessage] = {}
    for position, request in enumerate(requests):
        answer = by_tag.get(int(request.tag) | RESPONSE_FLAG)
        if answer is None and positional:
            answer = answers[position]
        if answer is not None:
            result[request.tag] = answer
    return result


def _as_int(value: RscpValue) -> int | None:
    if isinstance(value, bool):
        return int(value)
    return value if isinstance(value, int) else None


def _as_float(value: RscpValue) -> float | None:
    if isinstance(value, bool):
        return float(value)
    return float(value) if isinstance(value, (int, float)) else None


def _as_bool(value: RscpValue) -> bool | None:
    return bool(value) if isinstance(value, (bool, int)) else None
