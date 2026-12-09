"""High-performance pure-Python Borsh serializer/deserializer and Anchor discriminator helpers."""

from __future__ import annotations

import struct
from collections.abc import Callable, Sequence
from hashlib import sha256
from typing import TypeVar

from .publickey import PublicKey, PublicKeyLike

T = TypeVar("T")

_U8 = struct.Struct("<B")
_I8 = struct.Struct("<b")
_U16 = struct.Struct("<H")
_I16 = struct.Struct("<h")
_U32 = struct.Struct("<I")
_I32 = struct.Struct("<i")
_U64 = struct.Struct("<Q")
_I64 = struct.Struct("<q")
_F32 = struct.Struct("<f")
_F64 = struct.Struct("<d")


def anchor_instruction_discriminator(name: str) -> bytes:
    """Return the 8-byte Anchor instruction discriminator ``sha256("global:<name>")[:8]``."""
    return sha256(f"global:{name}".encode()).digest()[:8]


def anchor_account_discriminator(name: str) -> bytes:
    """Return the 8-byte Anchor account discriminator ``sha256("account:<name>")[:8]``."""
    return sha256(f"account:{name}".encode()).digest()[:8]


def anchor_event_discriminator(name: str) -> bytes:
    """Return the 8-byte Anchor event discriminator ``sha256("event:<name>")[:8]``."""
    return sha256(f"event:{name}".encode()).digest()[:8]


def spl_discriminator(namespace: str, name: str) -> bytes:
    """Return the 8-byte SPL interface discriminator ``sha256("<namespace>:<name>")[:8]``."""
    return sha256(f"{namespace}:{name}".encode()).digest()[:8]


class BorshWriter:
    """Fast sequential pure-Python Borsh binary writer."""

    __slots__ = ("_buf",)

    def __init__(self) -> None:
        self._buf = bytearray()

    def write_bool(self, value: bool) -> BorshWriter:
        self._buf.append(1 if value else 0)
        return self

    def write_u8(self, value: int) -> BorshWriter:
        self._buf.extend(_U8.pack(value))
        return self

    def write_i8(self, value: int) -> BorshWriter:
        self._buf.extend(_I8.pack(value))
        return self

    def write_u16(self, value: int) -> BorshWriter:
        self._buf.extend(_U16.pack(value))
        return self

    def write_i16(self, value: int) -> BorshWriter:
        self._buf.extend(_I16.pack(value))
        return self

    def write_u32(self, value: int) -> BorshWriter:
        self._buf.extend(_U32.pack(value))
        return self

    def write_i32(self, value: int) -> BorshWriter:
        self._buf.extend(_I32.pack(value))
        return self

    def write_u64(self, value: int) -> BorshWriter:
        self._buf.extend(_U64.pack(value))
        return self

    def write_i64(self, value: int) -> BorshWriter:
        self._buf.extend(_I64.pack(value))
        return self

    def write_u128(self, value: int) -> BorshWriter:
        if not 0 <= value < (1 << 128):
            raise ValueError("Value must fit in unsigned 128-bit integer")
        self._buf.extend(value.to_bytes(16, "little"))
        return self

    def write_i128(self, value: int) -> BorshWriter:
        if not -(1 << 127) <= value < (1 << 127):
            raise ValueError("Value must fit in signed 128-bit integer")
        self._buf.extend(value.to_bytes(16, "little", signed=True))
        return self

    def write_f32(self, value: float) -> BorshWriter:
        self._buf.extend(_F32.pack(value))
        return self

    def write_f64(self, value: float) -> BorshWriter:
        self._buf.extend(_F64.pack(value))
        return self

    def write_fixed_bytes(self, data: bytes | bytearray | memoryview) -> BorshWriter:
        self._buf.extend(data)
        return self

    def write_bytes(self, data: bytes | bytearray | memoryview) -> BorshWriter:
        self._buf.extend(_U32.pack(len(data)))
        self._buf.extend(data)
        return self

    def write_string(self, value: str) -> BorshWriter:
        encoded = value.encode("utf-8")
        self._buf.extend(_U32.pack(len(encoded)))
        self._buf.extend(encoded)
        return self

    def write_pubkey(self, value: PublicKeyLike) -> BorshWriter:
        pk = value if isinstance(value, PublicKey) else PublicKey(value)
        self._buf.extend(pk._bytes)
        return self

    def write_option(
        self,
        value: T | None,
        writer: Callable[[BorshWriter, T], object],
    ) -> BorshWriter:
        if value is None:
            self._buf.append(0)
        else:
            self._buf.append(1)
            writer(self, value)
        return self

    def write_vec(
        self,
        items: Sequence[T],
        writer: Callable[[BorshWriter, T], object],
    ) -> BorshWriter:
        self._buf.extend(_U32.pack(len(items)))
        for item in items:
            writer(self, item)
        return self

    def to_bytes(self) -> bytes:
        return bytes(self._buf)

    def __bytes__(self) -> bytes:
        return bytes(self._buf)

    def __len__(self) -> int:
        return len(self._buf)


class BorshReader:
    """Fast zero-copy cursor-based pure-Python Borsh binary reader."""

    __slots__ = ("_raw", "_offset", "_len")

    def __init__(self, data: bytes | bytearray | memoryview, offset: int = 0) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        self._raw = bytes(data) if type(data) is not bytes else data
        self._offset = offset
        self._len = len(self._raw)

    @property
    def offset(self) -> int:
        return self._offset

    @property
    def remaining(self) -> int:
        return self._len - self._offset

    def _advance(self, size: int) -> int:
        pos = self._offset
        end = pos + size
        if end > self._len:
            raise ValueError(
                f"Borsh buffer underflow: needed {size} bytes at offset {pos}, "
                f"only {self._len - pos} remaining"
            )
        self._offset = end
        return pos

    def read_bool(self) -> bool:
        pos = self._advance(1)
        val = self._raw[pos]
        if val not in (0, 1):
            raise ValueError(f"Invalid Borsh boolean byte: {val}")
        return val == 1

    def read_u8(self) -> int:
        return self._raw[self._advance(1)]

    def read_i8(self) -> int:
        return _I8.unpack_from(self._raw, self._advance(1))[0]

    def read_u16(self) -> int:
        return _U16.unpack_from(self._raw, self._advance(2))[0]

    def read_i16(self) -> int:
        return _I16.unpack_from(self._raw, self._advance(2))[0]

    def read_u32(self) -> int:
        return _U32.unpack_from(self._raw, self._advance(4))[0]

    def read_i32(self) -> int:
        return _I32.unpack_from(self._raw, self._advance(4))[0]

    def read_u64(self) -> int:
        return _U64.unpack_from(self._raw, self._advance(8))[0]

    def read_i64(self) -> int:
        return _I64.unpack_from(self._raw, self._advance(8))[0]

    def read_u128(self) -> int:
        pos = self._advance(16)
        return int.from_bytes(self._raw[pos : pos + 16], "little")

    def read_i128(self) -> int:
        pos = self._advance(16)
        return int.from_bytes(self._raw[pos : pos + 16], "little", signed=True)

    def read_f32(self) -> float:
        return _F32.unpack_from(self._raw, self._advance(4))[0]

    def read_f64(self) -> float:
        return _F64.unpack_from(self._raw, self._advance(8))[0]

    def read_fixed_bytes(self, length: int) -> bytes:
        pos = self._advance(length)
        return self._raw[pos : pos + length]

    def read_bytes(self) -> bytes:
        length = self.read_u32()
        return self.read_fixed_bytes(length)

    def read_string(self) -> str:
        return self.read_bytes().decode("utf-8")

    def read_pubkey(self) -> PublicKey:
        return PublicKey._from_trusted_bytes(self.read_fixed_bytes(32))

    def read_option(self, reader: Callable[[BorshReader], T]) -> T | None:
        present = self.read_bool()
        if not present:
            return None
        return reader(self)

    def read_vec(self, reader: Callable[[BorshReader], T]) -> list[T]:
        count = self.read_u32()
        return [reader(self) for _ in range(count)]


__all__ = [
    "BorshReader",
    "BorshWriter",
    "anchor_account_discriminator",
    "anchor_event_discriminator",
    "anchor_instruction_discriminator",
    "spl_discriminator",
]
