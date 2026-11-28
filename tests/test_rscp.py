"""Tests for the protocol layer (cipher, codec, message helpers)."""

from __future__ import annotations

from datetime import UTC, datetime
import os
import struct
import zlib

import pytest

from aioe3dc.exceptions import E3DCProtocolError
from aioe3dc.rscp import (
    FrameReader,
    RscpCipher,
    RscpError,
    RscpMessage,
    RscpTag,
    RscpType,
    decode_frame,
    decode_items,
    encode_frame,
    encode_items,
    pair_answers,
    response_tag,
    to_tag,
)
from aioe3dc.rscp.cipher import BLOCK_SIZE, Rijndael256, derive_key
from aioe3dc.rscp.codec import decode_item, encode_item

# --------------------------------------------------------------------------- cipher


def test_cipher_matches_reference_implementation() -> None:
    """Cross check against py3rijndael, the implementation used by python-e3dc."""
    py3rijndael = pytest.importorskip("py3rijndael")
    for _ in range(20):
        key = os.urandom(32)
        block = os.urandom(32)
        reference = py3rijndael.Rijndael(key, block_size=32)
        ours = Rijndael256(key)
        assert ours.encrypt_block(block) == reference.encrypt(block)
        assert ours.decrypt_block(block) == reference.decrypt(block)


def test_cbc_stream_matches_reference() -> None:
    """The CBC chain must continue across messages like python-e3dc does."""
    py3rijndael = pytest.importorskip("py3rijndael")
    key = derive_key("secret")
    cipher = RscpCipher("secret")
    iv = b"\xff" * 32
    for size in (1, 31, 32, 33, 100, 64):
        plain = os.urandom(size)
        expected = py3rijndael.RijndaelCbc(
            key, iv, padding=py3rijndael.ZeroPadding(32), block_size=32
        ).encrypt(plain)
        assert cipher.encrypt(plain) == expected
        iv = expected[-32:]


def test_known_vector() -> None:
    """Fixed vector so the test also runs without the reference library."""
    cipher = RscpCipher("key")
    out = cipher.encrypt(b"hello")
    assert len(out) == BLOCK_SIZE
    assert RscpCipher("key").decrypt(out) == b"hello".ljust(32, b"\x00")


@pytest.mark.parametrize("chunk", [1, 7, 31, 32, 33, 1000])
def test_streaming_decrypt(chunk: int) -> None:
    sender = RscpCipher("k")
    receiver = RscpCipher("k")
    messages = [os.urandom(n) for n in (5, 64, 100, 33)]
    blob = b"".join(sender.encrypt(m) for m in messages)
    plain = b"".join(
        receiver.decrypt(blob[i : i + chunk]) for i in range(0, len(blob), chunk)
    )
    assert plain == b"".join(m.ljust(-(-len(m) // 32) * 32, b"\x00") for m in messages)


def test_key_validation() -> None:
    assert derive_key("abc") == b"abc" + b"\xff" * 29
    with pytest.raises(ValueError, match="longer"):
        derive_key("x" * 33)
    with pytest.raises(ValueError, match="exactly"):
        Rijndael256(b"short")


# --------------------------------------------------------------------------- codec

ROUNDTRIP = [
    RscpMessage.request(RscpTag.EMS_REQ_POWER_PV),
    RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Int32, -1234),
    RscpMessage(RscpTag.EMS_BAT_SOC, RscpType.UChar8, 99),
    RscpMessage(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.Bool, True),
    RscpMessage(RscpTag.EMS_AUTARKY, RscpType.Float32, 0.5),
    RscpMessage(RscpTag.DB_AUTARKY, RscpType.Double64, 12.25),
    RscpMessage(RscpTag.PM_INDEX, RscpType.Uint16, 65535),
    RscpMessage(RscpTag.DB_REQ_HISTORY_TIME_START, RscpType.Uint64, 2**40),
    RscpMessage(RscpTag.EMS_SET_POWER, RscpType.Int64, -(2**40)),
    RscpMessage(RscpTag.EMS_RES_POWERSAVE_ENABLED, RscpType.Char8, -1),
    RscpMessage(RscpTag.INFO_SERIAL_NUMBER, RscpType.CString, "S10-12345 äöü"),
    RscpMessage(RscpTag.WB_EXTERN_DATA, RscpType.ByteArray, b"\x01\x02\x00"),
    RscpMessage(RscpTag.PM_ACTIVE_PHASES, RscpType.Bitfield, b"\x07"),
    RscpMessage(
        RscpTag.INFO_UTC_TIME,
        RscpType.Timestamp,
        datetime(2026, 11, 28, 12, 30, 15, 250000, tzinfo=UTC),
    ),
    RscpMessage(RscpTag.BAT_DATA, RscpType.Error, RscpError.RSCP_ERR_NOT_AVAILABLE),
    RscpMessage.container(
        RscpTag.WB_DATA,
        RscpMessage(RscpTag.WB_INDEX, RscpType.UChar8, 0),
        RscpMessage.container(
            RscpTag.WB_EXTERN_DATA_ALG,
            RscpMessage(RscpTag.WB_EXTERN_DATA, RscpType.ByteArray, b"\x00" * 8),
        ),
    ),
]


@pytest.mark.parametrize("message", ROUNDTRIP, ids=repr)
def test_item_roundtrip(message: RscpMessage) -> None:
    assert decode_item(encode_item(message)) == message


def test_known_encoding() -> None:
    """Byte layout must match python-e3dc's encoder."""
    data = encode_item(RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Int32, 1000))
    assert data == struct.pack("<IBHi", 0x01800001, 0x06, 4, 1000)


def test_unknown_tag_is_kept() -> None:
    raw = struct.pack("<IBHB", 0x7FFFFFF0, RscpType.UChar8, 1, 5)
    item = decode_item(raw)
    assert item.tag == 0x7FFFFFF0
    assert not isinstance(item.tag, RscpTag)
    assert encode_item(item) == raw


def test_unknown_error_code() -> None:
    raw = struct.pack("<IBHI", RscpTag.BAT_DATA, RscpType.Error, 4, 4711)
    assert decode_item(raw).value is RscpError.UNKNOWN


@pytest.mark.parametrize(
    "raw",
    [
        b"\x01\x00",  # truncated header
        struct.pack("<IBH", RscpTag.EMS_POWER_PV, RscpType.Int32, 8) + b"\x00",
        struct.pack("<IBH", RscpTag.EMS_POWER_PV, 0x42, 0),  # unknown type
        struct.pack("<IBH", RscpTag.EMS_POWER_PV, RscpType.Int32, 2) + b"\x00\x00",
    ],
)
def test_decode_errors(raw: bytes) -> None:
    with pytest.raises(E3DCProtocolError):
        decode_items(raw)


@pytest.mark.parametrize(
    ("message", "exc"),
    [
        (RscpMessage(RscpTag.EMS_BAT_SOC, RscpType.UChar8, 300), ValueError),
        (RscpMessage(RscpTag.EMS_BAT_SOC, RscpType.UChar8, "x"), TypeError),
        (RscpMessage(RscpTag.WB_DATA, RscpType.Container, 5), TypeError),
        (RscpMessage(RscpTag.WB_EXTERN_DATA, RscpType.ByteArray, "x"), TypeError),
        (
            RscpMessage(RscpTag.INFO_SERIAL_NUMBER, RscpType.CString, b"x" * 70000),
            ValueError,
        ),
    ],
)
def test_encode_errors(message: RscpMessage, exc: type[Exception]) -> None:
    with pytest.raises(exc):
        encode_item(message)


def test_frame_roundtrip_and_layout() -> None:
    items = ROUNDTRIP[:3]
    frame = encode_frame(items, now=1_700_000_000.5)
    assert frame[:4] == b"\xe3\xdc\x00\x11"
    assert struct.unpack_from("<qIH", frame, 4) == (
        1_700_000_000,
        500_000_000,
        len(encode_items(items)),
    )
    assert struct.unpack("<I", frame[-4:])[0] == zlib.crc32(frame[:-4])
    assert decode_frame(frame) == tuple(items)


def test_frame_crc_mismatch() -> None:
    frame = bytearray(encode_frame(ROUNDTRIP[:1]))
    frame[-1] ^= 0xFF
    with pytest.raises(E3DCProtocolError, match="CRC"):
        decode_frame(bytes(frame))


def test_frame_reader_handles_padding_and_chunks() -> None:
    frames = [encode_frame([m]) for m in ROUNDTRIP]
    stream = b"".join(f.ljust(-(-len(f) // 32) * 32, b"\x00") for f in frames)
    reader = FrameReader()
    result = []
    for i in range(0, len(stream), 13):
        result.extend(reader.feed(stream[i : i + 13]))
    assert [r[0] for r in result] == ROUNDTRIP
    assert reader.pending == 0


def test_frame_reader_rejects_garbage() -> None:
    with pytest.raises(E3DCProtocolError, match="magic"):
        FrameReader().feed(b"\x12\x34" + b"\x00" * 30)


# --------------------------------------------------------------------------- message


def test_message_helpers() -> None:
    msg = ROUNDTRIP[-1]
    assert msg.find(RscpTag.WB_INDEX) == RscpMessage(
        RscpTag.WB_INDEX, RscpType.UChar8, 0
    )
    assert msg.find_int(RscpTag.WB_INDEX) == 0
    assert msg.find_bytes(RscpTag.WB_EXTERN_DATA) == b"\x00" * 8
    assert msg.find(RscpTag.BAT_DATA) is None
    assert msg.child(RscpTag.WB_EXTERN_DATA) is None  # not a direct child
    assert msg.child(RscpTag.WB_EXTERN_DATA_ALG) is not None
    assert len(list(msg.iter_children(RscpTag.WB_INDEX))) == 1
    assert msg.find_str(RscpTag.WB_INDEX) is None

    err = RscpMessage(
        RscpTag.BAT_DATA, RscpType.Error, RscpError.RSCP_ERR_ACCESS_DENIED
    )
    assert err.is_error
    assert err.error is RscpError.RSCP_ERR_ACCESS_DENIED
    assert err.find_value(RscpTag.BAT_DATA) is None

    flag = RscpMessage(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.UChar8, 1)
    assert flag.find_bool(RscpTag.EMS_POWERSAVE_ENABLED) is True
    assert flag.find_float(RscpTag.EMS_POWERSAVE_ENABLED) == 1.0
    boolean = RscpMessage(RscpTag.EMS_POWERSAVE_ENABLED, RscpType.Bool, True)
    assert boolean.find_int(RscpTag.EMS_POWERSAVE_ENABLED) == 1


def test_tag_helpers() -> None:
    assert to_tag("EMS_REQ_POWER_PV") is RscpTag.EMS_REQ_POWER_PV
    assert to_tag(0x01000001) is RscpTag.EMS_REQ_POWER_PV
    assert to_tag(0x7FFFFFF0) == 0x7FFFFFF0
    assert response_tag(RscpTag.EMS_REQ_POWER_PV) is RscpTag.EMS_POWER_PV


def test_to_dict_is_json_friendly() -> None:
    root = RscpMessage.container(RscpTag.WB_DATA, *ROUNDTRIP)
    data = root.to_dict()
    assert data["tag"] == "WB_DATA"
    assert isinstance(data["value"], list)
    assert "RscpMessage(WB_DATA" in repr(root)


def test_pair_answers_uses_numbers_not_names() -> None:
    requests = [
        RscpMessage.request(RscpTag.EMS_REQ_SYS_STATUS),
        RscpMessage.request(RscpTag.EMS_REQ_POWER_PV),
    ]
    # EMS_REQ_SYS_STATUS is answered by the tag that is *named* EMS_GET_SYS_SPECS
    status = RscpMessage(RscpTag.EMS_GET_SYS_SPECS, RscpType.Uint32, 5)
    power = RscpMessage(RscpTag.EMS_POWER_PV, RscpType.Int32, 100)
    paired = pair_answers(requests, [power, status])
    assert paired[RscpTag.EMS_REQ_SYS_STATUS] is status
    assert paired[RscpTag.EMS_REQ_POWER_PV] is power


def test_pair_answers_positional_fallback() -> None:
    requests = [RscpMessage.request(0x01000001), RscpMessage.request(0x01000002)]
    odd = [
        RscpMessage(0x7F000001, RscpType.Int32, 1),
        RscpMessage(RscpTag.EMS_POWER_BAT, RscpType.Int32, 2),
    ]
    paired = pair_answers(requests, odd)
    assert paired[RscpTag.EMS_REQ_POWER_PV].value == 1
    assert paired[RscpTag.EMS_REQ_POWER_BAT].value == 2
    # without a complete answer list unmatched requests are left out
    assert pair_answers(requests, odd[1:]) == {RscpTag.EMS_REQ_POWER_BAT: odd[1]}


# --------------------------------------------------------------------------- real device quirks


def test_timestamp_fraction_is_microseconds() -> None:
    """S10 E sends microseconds in the field the spec calls nanoseconds."""
    raw = struct.pack(
        "<IBHqi", RscpTag.INFO_UTC_TIME, RscpType.Timestamp, 12, 1_795_867_515, 134_000
    )
    value = decode_item(raw).value
    assert isinstance(value, datetime)
    assert value.microsecond == 134_000
    # a value that can only be nanoseconds is still understood
    raw = struct.pack(
        "<IBHqi",
        RscpTag.INFO_UTC_TIME,
        RscpType.Timestamp,
        12,
        1_795_867_515,
        500_000_000,
    )
    value = decode_item(raw).value
    assert isinstance(value, datetime)
    assert value.microsecond == 500_000


def test_cstring_padding_is_stripped() -> None:
    data = b"15725FMT034DM0\xff\xff"
    raw = (
        struct.pack("<IBH", RscpTag.BAT_DCB_SERIALCODE, RscpType.CString, len(data))
        + data
    )
    assert decode_item(raw).value == "15725FMT034DM0"
    # leading / inner whitespace is data (PVI versions look like " MAIN HW06")
    data = b" MAIN HW06 2.072"
    raw = (
        struct.pack("<IBH", RscpTag.PVI_VERSION_MAIN, RscpType.CString, len(data))
        + data
    )
    assert decode_item(raw).value == " MAIN HW06 2.072"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # seconds in the upper 32 bit half (python-e3dc's summing layout)
        (
            struct.pack("<iii", 0, 1_700_000_000, 0),
            datetime.fromtimestamp(1_700_000_000, tz=UTC),
        ),
        # seconds in the lower half, spec conform
        (
            struct.pack("<qi", 1_700_000_000, 0),
            datetime.fromtimestamp(1_700_000_000, tz=UTC),
        ),
    ],
)
def test_timestamp_layouts(payload: bytes, expected: datetime) -> None:
    raw = (
        struct.pack(
            "<IBH",
            RscpTag.EMS_MANUAL_CHARGE_LASTSTART,
            RscpType.Timestamp,
            len(payload),
        )
        + payload
    )
    assert decode_item(raw).value == expected


@pytest.mark.parametrize(
    "payload",
    [
        struct.pack("<qi", 2**62 + 5, 0),  # beyond year 9999, no valid layout
        b"\x01\x02\x03\x04",  # too short
    ],
)
def test_undecodable_timestamp_does_not_break_answer(payload: bytes) -> None:
    tail = struct.pack(
        "<IBH?", RscpTag.EMS_MANUAL_CHARGE_ACTIVE, RscpType.Bool, 1, True
    )
    item = (
        struct.pack(
            "<IBH",
            RscpTag.EMS_MANUAL_CHARGE_LASTSTART,
            RscpType.Timestamp,
            len(payload),
        )
        + payload
    )
    container = (
        struct.pack(
            "<IBH",
            RscpTag.EMS_GET_MANUAL_CHARGE,
            RscpType.Container,
            len(item) + len(tail),
        )
        + item
        + tail
    )
    message = decode_item(container)
    assert message.find_value(RscpTag.EMS_MANUAL_CHARGE_LASTSTART) == payload
    assert message.find_datetime(RscpTag.EMS_MANUAL_CHARGE_LASTSTART) is None
    assert message.find_bool(RscpTag.EMS_MANUAL_CHARGE_ACTIVE) is True


def test_unset_timestamp_from_real_device() -> None:
    """EMS_MANUAL_CHARGE_LASTSTART of an S10 E that never did a manual charge."""
    payload = bytes.fromhex("0aa52f849cf7ffff001cc2d1")
    raw = (
        struct.pack("<IBH", RscpTag.EMS_MANUAL_CHARGE_LASTSTART, RscpType.Timestamp, 12)
        + payload
    )
    item = decode_item(raw)
    assert item.value is None
    assert encode_item(item) == raw  # None is sent back as the device sentinel
