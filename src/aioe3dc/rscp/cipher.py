"""Rijndael-256 (256 bit block, 256 bit key) in CBC mode as used by RSCP.

RSCP does *not* use AES: it uses the original Rijndael cipher with a 32 byte
block size, which is not offered by common crypto libraries. This module is a
small, dependency free, table driven implementation of exactly that variant.

Both directions keep their CBC chaining state across calls, because an RSCP
session is one continuous CBC stream per direction:

* the key is the user configured RSCP password, right padded with ``0xFF``
* the initial IV of both directions is 32 bytes of ``0xFF``
* plaintext is zero padded to the block size before encryption
"""

from __future__ import annotations

from typing import Final

BLOCK_SIZE: Final = 32
KEY_SIZE: Final = 32
_NB: Final = BLOCK_SIZE // 4  # columns per state
_NK: Final = KEY_SIZE // 4  # key words
_NR: Final = 14  # rounds for Nb = Nk = 8
# ShiftRows offsets for row 1..3 with Nb == 8
_C1: Final = 1
_C2: Final = 3
_C3: Final = 4


def _build_tables() -> tuple[
    list[int],
    list[int],
    tuple[list[int], list[int], list[int], list[int]],
    tuple[list[int], list[int], list[int], list[int]],
]:
    """Build S-boxes and the combined round tables."""

    def xtime(a: int) -> int:
        a <<= 1
        return (a ^ 0x11B) & 0xFF if a & 0x100 else a

    def mul(a: int, b: int) -> int:
        result = 0
        while b:
            if b & 1:
                result ^= a
            a = xtime(a)
            b >>= 1
        return result

    # multiplicative inverse via exp/log tables (generator 3)
    exp = [0] * 255
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = mul(x, 3)

    sbox = [0] * 256
    for i in range(256):
        inv = 0 if i == 0 else exp[(255 - log[i]) % 255]
        s = inv
        for shift in range(1, 5):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        sbox[i] = s ^ 0x63
    inv_sbox = [0] * 256
    for i, s in enumerate(sbox):
        inv_sbox[s] = i

    def ror8(word: int) -> int:
        return ((word >> 8) | (word << 24)) & 0xFFFFFFFF

    te0 = []
    td0 = []
    for i in range(256):
        s = sbox[i]
        te0.append((mul(s, 2) << 24) | (s << 16) | (s << 8) | mul(s, 3))
        si = inv_sbox[i]
        td0.append(
            (mul(si, 14) << 24) | (mul(si, 9) << 16) | (mul(si, 13) << 8) | mul(si, 11)
        )
    te1 = [ror8(w) for w in te0]
    te2 = [ror8(w) for w in te1]
    te3 = [ror8(w) for w in te2]
    td1 = [ror8(w) for w in td0]
    td2 = [ror8(w) for w in td1]
    td3 = [ror8(w) for w in td2]
    return sbox, inv_sbox, (te0, te1, te2, te3), (td0, td1, td2, td3)


_SBOX, _INV_SBOX, _TE, _TD = _build_tables()


def _expand_key(key: bytes) -> tuple[list[list[int]], list[list[int]]]:
    """Return encryption and (equivalent inverse cipher) decryption round keys."""
    sbox = _SBOX
    total = _NB * (_NR + 1)
    words = [int.from_bytes(key[4 * i : 4 * i + 4], "big") for i in range(_NK)]
    rcon = 1
    for i in range(_NK, total):
        temp = words[i - 1]
        if i % _NK == 0:
            temp = ((temp << 8) | (temp >> 24)) & 0xFFFFFFFF  # RotWord
            temp = _sub_word(temp, sbox) ^ (rcon << 24)
            rcon = (rcon << 1) ^ (0x11B if rcon & 0x80 else 0)
        elif i % _NK == 4:
            temp = _sub_word(temp, sbox)
        words.append(words[i - _NK] ^ temp)

    enc = [words[r * _NB : (r + 1) * _NB] for r in range(_NR + 1)]

    # Equivalent inverse cipher: reverse order, InvMixColumns on inner keys.
    td0, td1, td2, td3 = _TD
    dec = [list(enc[_NR])]
    # InvMixColumns(w) is TdX[Sbox[b]] combined over the bytes of w
    dec.extend(
        [
            td0[sbox[w >> 24]]
            ^ td1[sbox[(w >> 16) & 0xFF]]
            ^ td2[sbox[(w >> 8) & 0xFF]]
            ^ td3[sbox[w & 0xFF]]
            for w in enc[r]
        ]
        for r in range(_NR - 1, 0, -1)
    )
    dec.append(list(enc[0]))
    return enc, dec


def _sub_word(word: int, sbox: list[int]) -> int:
    return (
        (sbox[word >> 24] << 24)
        | (sbox[(word >> 16) & 0xFF] << 16)
        | (sbox[(word >> 8) & 0xFF] << 8)
        | sbox[word & 0xFF]
    )


class Rijndael256:
    """Raw Rijndael block cipher with 256 bit block and key size."""

    __slots__ = ("_dec_keys", "_enc_keys")

    def __init__(self, key: bytes) -> None:
        """Initialize the cipher with a 32 byte key."""
        if len(key) != KEY_SIZE:
            msg = f"key must be exactly {KEY_SIZE} bytes"
            raise ValueError(msg)
        self._enc_keys, self._dec_keys = _expand_key(key)

    def encrypt_block(self, block: bytes) -> bytes:
        """Encrypt a single 32 byte block."""
        te0, te1, te2, te3 = _TE
        keys = self._enc_keys
        state = [
            int.from_bytes(block[4 * c : 4 * c + 4], "big") ^ keys[0][c]
            for c in range(_NB)
        ]
        for r in range(1, _NR):
            rk = keys[r]
            s = state
            state = [
                te0[s[c] >> 24]
                ^ te1[(s[(c + _C1) % _NB] >> 16) & 0xFF]
                ^ te2[(s[(c + _C2) % _NB] >> 8) & 0xFF]
                ^ te3[s[(c + _C3) % _NB] & 0xFF]
                ^ rk[c]
                for c in range(_NB)
            ]
        sbox = _SBOX
        rk = keys[_NR]
        s = state
        out = bytearray()
        for c in range(_NB):
            word = (
                (sbox[s[c] >> 24] << 24)
                | (sbox[(s[(c + _C1) % _NB] >> 16) & 0xFF] << 16)
                | (sbox[(s[(c + _C2) % _NB] >> 8) & 0xFF] << 8)
                | sbox[s[(c + _C3) % _NB] & 0xFF]
            ) ^ rk[c]
            out += word.to_bytes(4, "big")
        return bytes(out)

    def decrypt_block(self, block: bytes) -> bytes:
        """Decrypt a single 32 byte block."""
        td0, td1, td2, td3 = _TD
        keys = self._dec_keys
        state = [
            int.from_bytes(block[4 * c : 4 * c + 4], "big") ^ keys[0][c]
            for c in range(_NB)
        ]
        for r in range(1, _NR):
            rk = keys[r]
            s = state
            state = [
                td0[s[c] >> 24]
                ^ td1[(s[(c - _C1) % _NB] >> 16) & 0xFF]
                ^ td2[(s[(c - _C2) % _NB] >> 8) & 0xFF]
                ^ td3[s[(c - _C3) % _NB] & 0xFF]
                ^ rk[c]
                for c in range(_NB)
            ]
        inv = _INV_SBOX
        rk = keys[_NR]
        s = state
        out = bytearray()
        for c in range(_NB):
            word = (
                (inv[s[c] >> 24] << 24)
                | (inv[(s[(c - _C1) % _NB] >> 16) & 0xFF] << 16)
                | (inv[(s[(c - _C2) % _NB] >> 8) & 0xFF] << 8)
                | inv[s[(c - _C3) % _NB] & 0xFF]
            ) ^ rk[c]
            out += word.to_bytes(4, "big")
        return bytes(out)


def derive_key(rscp_key: str | bytes) -> bytes:
    """Turn the user configured RSCP password into the 32 byte cipher key."""
    raw = rscp_key.encode("utf-8") if isinstance(rscp_key, str) else rscp_key
    if len(raw) > KEY_SIZE:
        msg = f"RSCP key must not be longer than {KEY_SIZE} bytes"
        raise ValueError(msg)
    return raw.ljust(KEY_SIZE, b"\xff")


def _xor(a: bytes, b: bytes) -> bytes:
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(
        BLOCK_SIZE, "big"
    )


class RscpCipher:
    """Stateful CBC encryptor / streaming decryptor for one RSCP session."""

    __slots__ = ("_cipher", "_dec_iv", "_enc_iv", "_pending")

    def __init__(self, rscp_key: str | bytes) -> None:
        """Initialize a fresh session state for the given RSCP key."""
        self._cipher = Rijndael256(derive_key(rscp_key))
        self._enc_iv = b"\xff" * BLOCK_SIZE
        self._dec_iv = b"\xff" * BLOCK_SIZE
        self._pending = b""

    def encrypt(self, plaintext: bytes) -> bytes:
        """Zero pad and encrypt ``plaintext``, continuing the CBC chain."""
        if remainder := len(plaintext) % BLOCK_SIZE:
            plaintext += b"\x00" * (BLOCK_SIZE - remainder)
        out = bytearray()
        iv = self._enc_iv
        encrypt_block = self._cipher.encrypt_block
        for offset in range(0, len(plaintext), BLOCK_SIZE):
            iv = encrypt_block(_xor(plaintext[offset : offset + BLOCK_SIZE], iv))
            out += iv
        self._enc_iv = iv
        return bytes(out)

    def decrypt(self, ciphertext: bytes) -> bytes:
        """Decrypt as many complete blocks as available.

        Incomplete trailing data is buffered until the next call, so this can be
        fed with arbitrary chunks as read from the socket.
        """
        data = self._pending + ciphertext
        usable = len(data) - len(data) % BLOCK_SIZE
        self._pending = data[usable:]
        out = bytearray()
        iv = self._dec_iv
        decrypt_block = self._cipher.decrypt_block
        for offset in range(0, usable, BLOCK_SIZE):
            block = data[offset : offset + BLOCK_SIZE]
            out += _xor(decrypt_block(block), iv)
            iv = block
        self._dec_iv = iv
        return bytes(out)
