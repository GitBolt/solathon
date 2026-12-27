from __future__ import annotations

from collections.abc import Sequence

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .core.base58 import b58decode, b58encode, b58encode_str
from .publickey import PublicKey, PublicKeyLike

_DEFAULT_SIGNATURE_BYTES = bytes(64)
_MAX_BASE58_LENGTH = 88  # longest Base58 text that can encode 64 bytes


def _signature_bytes(value: object) -> bytes:
    """Return an immutable copy of a signature; ``bytes(64)`` must not be one."""
    if type(value) is bytes:
        return value
    if isinstance(value, Signature):
        return value._bytes
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise TypeError("Signature must be bytes-like or a Signature")


def _message_bytes(message: object) -> bytes:
    """Normalize a message the same way for signing and for verifying."""
    if type(message) is bytes:
        return message
    if isinstance(message, str):
        return message.encode("utf-8")
    if isinstance(message, (bytes, bytearray, memoryview)):
        return bytes(message)
    raise TypeError("Message argument must be either string or bytes")


class Signature:
    """An immutable, high-performance pure-Python 64-byte Ed25519 signature."""

    LENGTH = 64

    __slots__ = ("_bytes", "_str", "_hash")

    def __init__(
        self,
        value: bytes | bytearray | memoryview | str | Sequence[int] | Signature,
    ) -> None:
        if type(value) is bytes:
            if len(value) != 64:
                raise ValueError(
                    f"Invalid signature: expected 64 bytes, got {len(value)}"
                )
            self._bytes: bytes = value
            self._str: str | None = None
            self._hash: int | None = None
            return

        if isinstance(value, Signature):
            self._bytes = value._bytes
            self._str = value._str
            self._hash = value._hash
            return

        if isinstance(value, str):
            # Decoding is quadratic, so bound untrusted text before decoding it.
            if len(value) > _MAX_BASE58_LENGTH:
                raise ValueError("Invalid signature: Base58 text is too long")
            try:
                raw = b58decode(value)
            except ValueError as error:
                raise ValueError("Invalid signature") from error
            if len(raw) != 64:
                raise ValueError(
                    f"Invalid signature: expected 64 bytes, got {len(raw)}"
                )
            self._bytes = raw
            self._str = value
            self._hash = None
            return

        if isinstance(value, int):
            raise TypeError("Signature cannot be an integer")

        try:
            raw = bytes(value)
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid signature") from error

        if len(raw) != 64:
            raise ValueError(f"Invalid signature: expected 64 bytes, got {len(raw)}")
        self._bytes = raw
        self._str = None
        self._hash = None

    @classmethod
    def _from_trusted_bytes(cls, raw: bytes) -> Signature:
        obj = cls.__new__(cls)
        obj._bytes = raw
        obj._str = None
        obj._hash = None
        return obj

    @classmethod
    def default(cls) -> Signature:
        """Return the all-zero 64-byte placeholder signature."""
        return cls._from_trusted_bytes(_DEFAULT_SIGNATURE_BYTES)

    @classmethod
    def from_bytes(cls, data: bytes | bytearray | memoryview) -> Signature:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("Signature bytes must be bytes-like")
        raw = bytes(data) if type(data) is not bytes else data
        if len(raw) != 64:
            raise ValueError(f"Invalid signature: expected 64 bytes, got {len(raw)}")
        return cls._from_trusted_bytes(raw)

    @classmethod
    def from_string(cls, value: str) -> Signature:
        if not isinstance(value, str):
            raise TypeError("Signature string must be a str")
        return cls(value)

    @property
    def byte_value(self) -> bytes:
        return self._bytes

    def verify(self, public_key: PublicKeyLike, message: bytes | str) -> bool:
        """Return True if this signature is valid for ``public_key`` over ``message``.

        Takes the same messages as :meth:`Keypair.sign_message`: a ``str`` is
        encoded as UTF-8 and bytes-like values are used as they are. Any other
        type raises ``TypeError``.
        """
        key = public_key if isinstance(public_key, PublicKey) else PublicKey(public_key)
        message = _message_bytes(message)
        try:
            VerifyKey(key._bytes).verify(message, self._bytes)
            return True
        except (BadSignatureError, TypeError, ValueError):
            return False

    def base58_encode(self) -> bytes:
        cached = self._str
        if cached is not None:
            return cached.encode("ascii")
        return b58encode(self._bytes)

    def __bytes__(self) -> bytes:
        return self._bytes

    def __str__(self) -> str:
        cached = self._str
        if cached is None:
            cached = b58encode_str(self._bytes)
            self._str = cached
        return cached

    def __repr__(self) -> str:
        return f"Signature('{self}')"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Signature):
            return self._bytes == other._bytes
        return NotImplemented

    def __reduce__(self) -> tuple[type[Signature], tuple[bytes]]:
        # Never pickle the cached hash: bytes hashing is salted per process.
        return type(self), (self._bytes,)

    def __hash__(self) -> int:
        cached = self._hash
        if cached is None:
            cached = hash(self._bytes)
            self._hash = cached
        return cached
