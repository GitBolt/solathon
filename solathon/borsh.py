"""High-performance pure-Python Borsh serializer/deserializer and Anchor discriminator helpers."""

from __future__ import annotations

import struct
from collections.abc import Callable, Mapping, Sequence, Set
from hashlib import sha256
from typing import Any, TypeVar

from .publickey import PublicKey, PublicKeyLike

T = TypeVar("T")
K = TypeVar("K")
V = TypeVar("V")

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


def _pack(layout: struct.Struct, value: float) -> bytes:
    try:
        return layout.pack(value)
    except (struct.error, OverflowError) as error:
        raise ValueError(f"Value cannot be encoded as {layout.format}: {error}") from (
            error
        )


def _reject_nan(value: float) -> float:
    if value != value:
        raise ValueError("Borsh does not allow NaN floats")
    return value


def _order_key(value: Any) -> Any:
    """Return a key that sorts like Rust's ``Ord`` for the same type."""
    if isinstance(value, PublicKey):
        return value._bytes
    if isinstance(value, tuple):
        return tuple(_order_key(item) for item in value)
    return value


def _next_order_key(previous: Any, value: Any, *, first: bool) -> Any:
    current = _order_key(value)
    if not first and not previous < current:
        raise ValueError("Borsh map keys and set items must be sorted and unique")
    return current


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
        self._buf.extend(_pack(_U8, value))
        return self

    def write_i8(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_I8, value))
        return self

    def write_u16(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_U16, value))
        return self

    def write_i16(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_I16, value))
        return self

    def write_u32(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_U32, value))
        return self

    def write_i32(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_I32, value))
        return self

    def write_u64(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_U64, value))
        return self

    def write_i64(self, value: int) -> BorshWriter:
        self._buf.extend(_pack(_I64, value))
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

    def write_u256(self, value: int) -> BorshWriter:
        """Append an unsigned 256-bit integer (32 little-endian bytes).

        Args:
            value: Integer from 0 to 2**256 - 1.

        Example:
            BorshWriter().write_u256(10**30)
        """
        if not 0 <= value < (1 << 256):
            raise ValueError("Value must fit in unsigned 256-bit integer")
        self._buf.extend(value.to_bytes(32, "little"))
        return self

    def write_i256(self, value: int) -> BorshWriter:
        """Append a signed 256-bit integer (32 little-endian bytes).

        Args:
            value: Integer from -2**255 to 2**255 - 1.

        Example:
            BorshWriter().write_i256(-5)
        """
        if not -(1 << 255) <= value < (1 << 255):
            raise ValueError("Value must fit in signed 256-bit integer")
        self._buf.extend(value.to_bytes(32, "little", signed=True))
        return self

    def write_f32(self, value: float) -> BorshWriter:
        self._buf.extend(_pack(_F32, _reject_nan(value)))
        return self

    def write_f64(self, value: float) -> BorshWriter:
        self._buf.extend(_pack(_F64, _reject_nan(value)))
        return self

    def write_fixed_bytes(self, data: bytes | bytearray | memoryview) -> BorshWriter:
        self._buf.extend(data)
        return self

    def write_bytes(self, data: bytes | bytearray | memoryview) -> BorshWriter:
        self._buf.extend(_pack(_U32, len(data)))
        self._buf.extend(data)
        return self

    def write_string(self, value: str) -> BorshWriter:
        encoded = value.encode("utf-8")
        self._buf.extend(_pack(_U32, len(encoded)))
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
        self._buf.extend(_pack(_U32, len(items)))
        for item in items:
            writer(self, item)
        return self

    def write_array(
        self,
        items: Sequence[T],
        writer: Callable[[BorshWriter, T], object],
    ) -> BorshWriter:
        """Append a fixed-length array ``[T; N]``, which has no length prefix.

        Args:
            items: Exactly ``N`` items.
            writer: Method or callback that writes one item.

        Example:
            BorshWriter().write_array([1, 2, 3], BorshWriter.write_u16)
        """
        for item in items:
            writer(self, item)
        return self

    def write_enum(
        self,
        variant: int,
        value: T | None = None,
        writer: Callable[[BorshWriter, T], object] | None = None,
    ) -> BorshWriter:
        """Append an enum: a u8 variant index followed by the variant's payload.

        Args:
            variant: Zero-based position of the variant in the Rust enum.
            value: Payload passed to ``writer``; unused without one.
            writer: Method or callback that writes the payload. Omit it for a
                variant without fields.

        Example:
            BorshWriter().write_enum(1, 500, BorshWriter.write_u64)
        """
        self.write_u8(variant)
        if writer is not None:
            writer(self, value)  # type: ignore[arg-type]
        return self

    def write_map(
        self,
        items: Mapping[K, V],
        key_writer: Callable[[BorshWriter, K], object],
        value_writer: Callable[[BorshWriter, V], object],
    ) -> BorshWriter:
        """Append a ``HashMap``/``BTreeMap``: a u32 count, then entries by key order.

        Args:
            items: Mapping to write; it is sorted by key as Borsh requires.
            key_writer: Method or callback that writes one key.
            value_writer: Method or callback that writes one value.

        Example:
            BorshWriter().write_map(
                {"a": 1}, BorshWriter.write_string, BorshWriter.write_u8
            )
        """
        self._buf.extend(_pack(_U32, len(items)))
        for key in sorted(items, key=_order_key):
            key_writer(self, key)
            value_writer(self, items[key])
        return self

    def write_set(
        self,
        items: Set[T],
        writer: Callable[[BorshWriter, T], object],
    ) -> BorshWriter:
        """Append a ``HashSet``/``BTreeSet``: a u32 count, then sorted items.

        Args:
            items: Set to write; it is sorted as Borsh requires.
            writer: Method or callback that writes one item.

        Example:
            BorshWriter().write_set({3, 1}, BorshWriter.write_u8)
        """
        return self.write_vec(sorted(items, key=_order_key), writer)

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
        if not 0 <= offset <= len(self._raw):
            raise ValueError("offset must be within the data")
        self._offset = offset
        self._len = len(self._raw)

    @property
    def offset(self) -> int:
        return self._offset

    @property
    def remaining(self) -> int:
        return self._len - self._offset

    def _advance(self, size: int) -> int:
        if size < 0:
            raise ValueError("Cannot read a negative number of bytes")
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

    def read_u256(self) -> int:
        """Read an unsigned 256-bit integer (32 little-endian bytes).

        Example:
            value = BorshReader(bytes(32)).read_u256()  # 0
        """
        return int.from_bytes(self.read_fixed_bytes(32), "little")

    def read_i256(self) -> int:
        """Read a signed 256-bit integer (32 little-endian bytes).

        Example:
            value = BorshReader(b"\xff" * 32).read_i256()  # -1
        """
        return int.from_bytes(self.read_fixed_bytes(32), "little", signed=True)

    def read_f32(self) -> float:
        return _reject_nan(_F32.unpack_from(self._raw, self._advance(4))[0])

    def read_f64(self) -> float:
        return _reject_nan(_F64.unpack_from(self._raw, self._advance(8))[0])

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
        items: list[T] = []
        for _ in range(count):
            start = self._offset
            items.append(reader(self))
            # A hostile count over a zero-sized element would never underflow.
            if self._offset == start:
                raise ValueError("Borsh does not allow vectors of zero-sized items")
        return items

    def read_array(self, length: int, reader: Callable[[BorshReader], T]) -> list[T]:
        """Read a fixed-length array ``[T; N]``, which has no length prefix.

        Args:
            length: Number of items ``N``.
            reader: Method or callback that reads one item.

        Example:
            items = BorshReader(b"\x01\x02").read_array(2, BorshReader.read_u8)
        """
        if length < 0:
            raise ValueError("Array length must not be negative")
        return [reader(self) for _ in range(length)]

    def read_enum(
        self, variants: Sequence[Callable[[BorshReader], Any] | None]
    ) -> tuple[int, Any]:
        """Read an enum and return ``(variant_index, payload)``.

        Args:
            variants: One payload reader per variant, in Rust declaration order.
                Use None for a variant without fields; its payload is None.

        Example:
            index, value = BorshReader(b"\x01\x07").read_enum(
                [None, BorshReader.read_u8]
            )
        """
        variant = self.read_u8()
        if variant >= len(variants):
            raise ValueError(f"Invalid Borsh enum variant: {variant}")
        reader = variants[variant]
        return variant, None if reader is None else reader(self)

    def read_map(
        self,
        key_reader: Callable[[BorshReader], K],
        value_reader: Callable[[BorshReader], V],
    ) -> dict[K, V]:
        """Read a ``HashMap``/``BTreeMap``, rejecting unsorted or repeated keys.

        Args:
            key_reader: Method or callback that reads one hashable key.
            value_reader: Method or callback that reads one value.

        Example:
            scores = reader.read_map(BorshReader.read_string, BorshReader.read_u64)
        """
        result: dict[K, V] = {}
        previous: Any = None
        for index in range(self.read_u32()):
            key = key_reader(self)
            previous = _next_order_key(previous, key, first=index == 0)
            result[key] = value_reader(self)
        return result

    def read_set(self, reader: Callable[[BorshReader], T]) -> set[T]:
        """Read a ``HashSet``/``BTreeSet``, rejecting unsorted or repeated items.

        Args:
            reader: Method or callback that reads one hashable item.

        Example:
            members = reader.read_set(BorshReader.read_pubkey)
        """
        result: set[T] = set()
        previous: Any = None
        for index in range(self.read_u32()):
            item = reader(self)
            previous = _next_order_key(previous, item, first=index == 0)
            result.add(item)
        return result


__all__ = [
    "BorshReader",
    "BorshWriter",
    "anchor_account_discriminator",
    "anchor_event_discriminator",
    "anchor_instruction_discriminator",
    "spl_discriminator",
]
