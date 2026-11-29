"""Binary encoding of RSCP items and frames.

Item layout (little endian)::

    uint32 tag | uint8 type | uint16 length | value[length]

Frame layout::

    0xE3 0xDC | ctrl (big endian, 0x0011 = version 1 + CRC flag)
    int64 seconds | uint32 nanoseconds | uint16 data length (little endian)
    data[length] | uint32 CRC32 over header+data (only if CRC flag is set)
"""

from __future__ import annotations

from datetime import UTC, datetime
import logging
import struct
import time
from typing import TYPE_CHECKING, Final
import zlib

from ..exceptions import E3DCProtocolError
from .message import RscpMessage, RscpValue, to_tag
from .tags import RscpError, RscpType

if TYPE_CHECKING:
    from collections.abc import Iterable

_LOGGER = logging.getLogger(__name__)

_ITEM_HEADER: Final = struct.Struct("<IBH")
_FRAME_MAGIC_CTRL: Final = struct.Struct(">HH")
_FRAME_TIME_LEN: Final = struct.Struct("<qIH")
_CRC: Final = struct.Struct("<I")
_TIMESTAMP: Final = struct.Struct("<qi")
# The RSCP spec calls the second field "nanoseconds", but real devices send
# microseconds (verified on an S10 E). Values >= 1e6 can only be nanoseconds.
_SUBSECOND_US: Final = 1_000_000

FRAME_MAGIC: Final = 0xE3DC
FRAME_CTRL_CRC: Final = 0x0010
FRAME_CTRL_VERSION_1: Final = 0x0001
FRAME_HEADER_SIZE: Final = _FRAME_MAGIC_CTRL.size + _FRAME_TIME_LEN.size  # 18
CRC_SIZE: Final = _CRC.size
MAX_ITEM_LENGTH: Final = 0xFFFF

_FIXED: Final[dict[RscpType, struct.Struct]] = {
    RscpType.Bool: struct.Struct("<?"),
    RscpType.Char8: struct.Struct("<b"),
    RscpType.UChar8: struct.Struct("<B"),
    RscpType.Int16: struct.Struct("<h"),
    RscpType.Uint16: struct.Struct("<H"),
    RscpType.Int32: struct.Struct("<i"),
    RscpType.Uint32: struct.Struct("<I"),
    RscpType.Int64: struct.Struct("<q"),
    RscpType.Uint64: struct.Struct("<Q"),
    RscpType.Float32: struct.Struct("<f"),
    RscpType.Double64: struct.Struct("<d"),
}

# --------------------------------------------------------------------------- items


def encode_item(message: RscpMessage) -> bytes:
    """Encode a single item including its children."""
    payload = _encode_value(message)
    if len(payload) > MAX_ITEM_LENGTH:
        msg = f"value of {message!r} exceeds {MAX_ITEM_LENGTH} bytes"
        raise ValueError(msg)
    return _ITEM_HEADER.pack(int(message.tag), message.type, len(payload)) + payload


def encode_items(messages: Iterable[RscpMessage]) -> bytes:
    """Encode a sequence of items back to back."""
    return b"".join(encode_item(message) for message in messages)


def _encode_value(message: RscpMessage) -> bytes:  # noqa: PLR0911, PLR0912
    rtype = message.type
    value = message.value
    if rtype is RscpType.NoneType:
        return b""
    if rtype is RscpType.Container:
        if not isinstance(value, tuple):
            msg = f"container {message!r} needs a tuple of RscpMessage"
            raise TypeError(msg)
        return encode_items(value)
    if fmt := _FIXED.get(rtype):
        if isinstance(value, (bool, int, float)):
            try:
                return fmt.pack(value)
            except struct.error as err:
                msg = f"value of {message!r} does not fit {rtype.name}"
                raise ValueError(msg) from err
        msg = f"{rtype.name} requires a number, got {type(value).__name__}"
        raise TypeError(msg)
    if rtype is RscpType.CString:
        if isinstance(value, str):
            return value.encode("utf-8")
        if isinstance(value, bytes):
            return value
    elif rtype in (RscpType.ByteArray, RscpType.Bitfield):
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
    elif rtype is RscpType.Timestamp:
        if value is None:
            return _UNSET_TIMESTAMP
        if isinstance(value, datetime):
            stamp = value.timestamp()
        elif isinstance(value, (int, float)):
            stamp = float(value)
        else:
            stamp = None
        if stamp is not None:
            seconds = int(stamp // 1)
            return _TIMESTAMP.pack(seconds, round((stamp - seconds) * 1e6))
    elif rtype is RscpType.Error and isinstance(value, int):
        return struct.pack("<I", int(value))
    msg = f"cannot encode {type(value).__name__} as {rtype.name}"
    raise TypeError(msg)


def decode_items(data: bytes | memoryview) -> tuple[RscpMessage, ...]:
    """Decode a buffer containing zero or more consecutive items."""
    view = memoryview(data)
    items: list[RscpMessage] = []
    offset = 0
    end = len(view)
    while offset < end:
        item, offset = _decode_item(view, offset, end)
        items.append(item)
    return tuple(items)


def decode_item(data: bytes | memoryview) -> RscpMessage:
    """Decode exactly one item."""
    view = memoryview(data)
    item, offset = _decode_item(view, 0, len(view))
    if offset != len(view):
        msg = f"{len(view) - offset} trailing bytes after item"
        raise E3DCProtocolError(msg)
    return item


def _decode_item(view: memoryview, offset: int, end: int) -> tuple[RscpMessage, int]:
    if end - offset < _ITEM_HEADER.size:
        msg = "truncated item header"
        raise E3DCProtocolError(msg)
    raw_tag, raw_type, length = _ITEM_HEADER.unpack_from(view, offset)
    start = offset + _ITEM_HEADER.size
    stop = start + length
    if stop > end:
        msg = f"item 0x{raw_tag:08X} claims {length} bytes, only {end - start} left"
        raise E3DCProtocolError(msg)
    try:
        rtype = RscpType(raw_type)
    except ValueError as err:
        msg = f"unknown RSCP type 0x{raw_type:02X} for tag 0x{raw_tag:08X}"
        raise E3DCProtocolError(msg) from err
    value = _decode_value(view[start:stop], rtype, raw_tag)
    return RscpMessage(to_tag(raw_tag), rtype, value), stop


_TIMESTAMP_HALVES: Final = struct.Struct("<iii")
# INT64_MIN microseconds split into seconds / nanoseconds, as sent by the device
_UNSET_TIMESTAMP: Final = _TIMESTAMP.pack(-9_223_372_036_854, -775_808_000)
_MAX_EPOCH: Final = 253402300799  # 9999-12-31, upper limit of datetime


def _to_datetime(seconds: int, fraction: int) -> datetime | None:
    if not 0 <= seconds <= _MAX_EPOCH:
        return None
    divisor = 1e6 if 0 <= fraction < _SUBSECOND_US else 1e9
    try:
        return datetime.fromtimestamp(seconds + fraction / divisor, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _decode_timestamp(data: bytes) -> datetime | bytes | None:
    """Decode a Timestamp item as leniently as possible.

    0. negative seconds mean "not set": E3/DC encodes unset times as INT64_MIN
       (e.g. ``EMS_MANUAL_CHARGE_LASTSTART`` before the first manual charge is
       ``-9223372036854 s, -775808000``) -> ``None``
    1. spec layout: int64 seconds + int32 sub-seconds
    2. seconds in the upper 32 bit half with an empty lower half (python-e3dc
       reads both halves and sums them, which yields the same result)
    3. otherwise the raw bytes are returned, so one odd value (e.g. an
       uninitialized ``EMS_MANUAL_CHARGE_LASTSTART``) cannot break the whole
       answer. Typed accessors like ``find_datetime`` then yield ``None``.
    """
    if len(data) >= _TIMESTAMP.size:
        seconds, fraction = _TIMESTAMP.unpack_from(data)
        if seconds < 0:
            return None
        if (value := _to_datetime(seconds, fraction)) is not None:
            return value
        low, high, fraction = _TIMESTAMP_HALVES.unpack_from(data)
        if low == 0 and (value := _to_datetime(high, fraction)) is not None:
            return value
    _LOGGER.debug("undecodable RSCP timestamp %s", data.hex())
    return data


def _decode_value(  # noqa: PLR0911
    raw: memoryview, rtype: RscpType, raw_tag: int
) -> RscpValue:
    try:
        if rtype is RscpType.NoneType:
            return None
        if rtype is RscpType.Container:
            return decode_items(raw)
        if fmt := _FIXED.get(rtype):
            value: bool | int | float = fmt.unpack_from(raw)[0]
            return value
        if rtype is RscpType.CString:
            # devices pad some strings (e.g. DCB serial codes) with NUL / 0xFF
            return bytes(raw).decode("utf-8", "replace").rstrip("\x00\ufffd")
        if rtype in (RscpType.ByteArray, RscpType.Bitfield):
            return bytes(raw)
        if rtype is RscpType.Timestamp:
            return _decode_timestamp(bytes(raw))
        if rtype is RscpType.Error:
            code = int.from_bytes(raw, "little")
            try:
                return RscpError(code)
            except ValueError:
                return RscpError.UNKNOWN
    except (struct.error, OverflowError, OSError, ValueError) as err:
        msg = f"cannot decode {rtype.name} value of tag 0x{raw_tag:08X}"
        raise E3DCProtocolError(msg) from err
    msg = f"unsupported RSCP type {rtype.name}"  # pragma: no cover
    raise E3DCProtocolError(msg)  # pragma: no cover


# --------------------------------------------------------------------------- frames


def encode_frame(messages: Iterable[RscpMessage], *, now: float | None = None) -> bytes:
    """Wrap items into a frame with CRC."""
    data = encode_items(messages)
    if len(data) > MAX_ITEM_LENGTH:
        msg = f"frame payload exceeds {MAX_ITEM_LENGTH} bytes"
        raise ValueError(msg)
    stamp = time.time() if now is None else now
    seconds = int(stamp)
    nanos = int((stamp - seconds) * 1e9)
    frame = (
        _FRAME_MAGIC_CTRL.pack(FRAME_MAGIC, FRAME_CTRL_VERSION_1 | FRAME_CTRL_CRC)
        + _FRAME_TIME_LEN.pack(seconds, nanos, len(data))
        + data
    )
    return frame + _CRC.pack(zlib.crc32(frame))


def frame_length(buffer: bytes | bytearray | memoryview) -> int | None:
    """Return the total length of the frame at the start of ``buffer``.

    Returns None if not enough bytes are available yet to know.

    Raises:
        E3DCProtocolError: if the buffer does not start with a frame.
    """
    if len(buffer) < _FRAME_MAGIC_CTRL.size:
        return None
    magic, ctrl = _FRAME_MAGIC_CTRL.unpack_from(buffer)
    if magic != FRAME_MAGIC:
        msg = f"invalid frame magic 0x{magic:04X}"
        raise E3DCProtocolError(msg)
    if len(buffer) < FRAME_HEADER_SIZE:
        return None
    length: int = _FRAME_TIME_LEN.unpack_from(buffer, _FRAME_MAGIC_CTRL.size)[2]
    return FRAME_HEADER_SIZE + length + (CRC_SIZE if ctrl & FRAME_CTRL_CRC else 0)


def decode_frame(frame: bytes | memoryview) -> tuple[RscpMessage, ...]:
    """Validate a complete frame and decode its items."""
    view = memoryview(frame)
    total = frame_length(view)
    if total is None or total != len(view):
        msg = "incomplete or oversized frame"
        raise E3DCProtocolError(msg)
    ctrl = _FRAME_MAGIC_CTRL.unpack_from(view)[1]
    length = _FRAME_TIME_LEN.unpack_from(view, _FRAME_MAGIC_CTRL.size)[2]
    if ctrl & FRAME_CTRL_CRC:
        expected = _CRC.unpack_from(view, total - CRC_SIZE)[0]
        if zlib.crc32(view[: total - CRC_SIZE]) != expected:
            msg = "frame CRC mismatch"
            raise E3DCProtocolError(msg)
    return decode_items(view[FRAME_HEADER_SIZE : FRAME_HEADER_SIZE + length])


class FrameReader:
    """Reassemble frames from a stream of decrypted bytes.

    Each encrypted message is zero padded to the cipher block size; padding
    bytes between frames are skipped (a frame never starts with ``0x00``).
    """

    __slots__ = ("_buffer",)

    def __init__(self) -> None:
        """Initialize an empty reader."""
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[tuple[RscpMessage, ...]]:
        """Add decrypted data and return all frames that are now complete."""
        self._buffer += data
        frames: list[tuple[RscpMessage, ...]] = []
        while True:
            skip = len(self._buffer) - len(self._buffer.lstrip(b"\x00"))
            if skip:
                del self._buffer[:skip]
            total = frame_length(self._buffer)
            if total is None or len(self._buffer) < total:
                return frames
            frame = bytes(self._buffer[:total])
            del self._buffer[:total]
            frames.append(decode_frame(frame))

    @property
    def pending(self) -> int:
        """Number of buffered bytes that do not yet form a frame."""
        return len(self._buffer)

    def clear(self) -> None:
        """Drop buffered data."""
        self._buffer.clear()
