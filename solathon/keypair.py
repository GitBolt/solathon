from __future__ import annotations

import json
from pathlib import Path

from nacl.public import PrivateKey as NaclPrivateKey
from nacl.signing import SignedMessage, SigningKey

from .core.base58 import b58decode, b58encode, b58encode_str
from .publickey import PublicKey
from .signature import Signature


class PrivateKey:
    """Immutable 64-byte Solana keypair material (32-byte seed + 32-byte pubkey)."""

    LENGTH = 64

    __slots__ = ("_byte_value",)

    def __init__(self, value: bytes | bytearray | memoryview) -> None:
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("Private key must be bytes-like")
        raw = bytes(value) if type(value) is not bytes else value
        if len(raw) != self.LENGTH:
            raise ValueError("Private key must contain 64 bytes")
        self._byte_value = raw

    @property
    def byte_value(self) -> bytes:
        return self._byte_value

    def __bytes__(self) -> bytes:
        return self._byte_value

    def __str__(self) -> str:
        return "<redacted>"

    def __repr__(self) -> str:
        return "PrivateKey(<redacted>)"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PrivateKey):
            return self._byte_value == other._byte_value
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._byte_value)

    def base58_encode(self) -> bytes:
        return b58encode(self._byte_value)


class Keypair:
    """High-performance Ed25519 Solana keypair with zero Rust dependencies."""

    __slots__ = ("key_pair", "public_key", "private_key")

    def __init__(
        self,
        value: SigningKey | NaclPrivateKey | bytes | None = None,
    ) -> None:
        if value is None:
            self.key_pair = SigningKey.generate()
        elif isinstance(value, SigningKey):
            self.key_pair = value
        elif isinstance(value, NaclPrivateKey):
            self.key_pair = SigningKey(bytes(value))
        elif isinstance(value, bytes) and len(value) == 32:
            self.key_pair = SigningKey(value)
        else:
            raise ValueError(
                "Keypair initialization value must be a 32-byte seed or a "
                "PyNaCl SigningKey/PrivateKey object"
            )
        verify_key = bytes(self.key_pair.verify_key)
        self.public_key = PublicKey._from_trusted_bytes(verify_key)
        self.private_key = PrivateKey(bytes(self.key_pair) + verify_key)

    def sign(self, message: str | bytes) -> SignedMessage:
        """Sign a message and return a PyNaCl ``SignedMessage`` (with ``.signature``)."""
        if isinstance(message, str):
            message = message.encode("utf-8")

        if isinstance(message, bytes):
            return self.key_pair.sign(message)

        raise TypeError("Message argument must be either string or bytes")

    def sign_message(self, message: bytes | str) -> Signature:
        """Sign a message and return a typed :class:`Signature`."""
        return Signature._from_trusted_bytes(self.sign(message).signature)

    def secret(self) -> bytes:
        """Return the 32-byte Ed25519 secret seed."""
        return bytes(self.key_pair)

    def to_base58_string(self) -> str:
        """Explicitly export the 64-byte keypair encoded as Base58 text."""
        return b58encode_str(self.private_key._byte_value)

    def to_json(self) -> str:
        """Explicitly export the 64-byte keypair as a Solana CLI JSON byte array."""
        return json.dumps(list(self.private_key._byte_value))

    def __bytes__(self) -> bytes:
        """Return the canonical 64-byte Solana keypair representation."""
        return self.private_key._byte_value

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Keypair):
            return self.private_key._byte_value == other.private_key._byte_value
        return NotImplemented

    def __repr__(self) -> str:
        return f"Keypair(public_key={self.public_key!r})"

    @classmethod
    def from_seed(cls, seed: bytes | bytearray | memoryview) -> Keypair:
        """Create a keypair from an Ed25519 32-byte seed."""
        if not isinstance(seed, (bytes, bytearray, memoryview)):
            raise TypeError("Keypair seed must be bytes-like")
        raw = bytes(seed) if type(seed) is not bytes else seed
        if len(raw) != 32:
            raise ValueError("Keypair seed must contain 32 bytes")
        return cls(raw)

    @classmethod
    def from_base58_string(cls, value: str) -> Keypair:
        """Create a keypair from a Base58-encoded 32-byte seed or 64-byte keypair."""
        if not isinstance(value, str):
            raise TypeError("Base58 keypair value must be a string")
        return cls.from_private_key(value)

    @classmethod
    def from_private_key(
        cls,
        private_key: str | list[int] | bytes | bytearray,
    ) -> Keypair:
        if isinstance(private_key, list):
            try:
                private_key = bytes(private_key)
            except (TypeError, ValueError) as error:
                raise ValueError("Private key list must contain byte values") from error
        elif isinstance(private_key, str):
            try:
                private_key = b58decode(private_key)
            except ValueError as error:
                raise ValueError("Private key must be valid base58") from error
        elif isinstance(private_key, bytearray):
            private_key = bytes(private_key)
        elif not isinstance(private_key, bytes):
            raise TypeError("Private key must be base58 text or a byte sequence")

        if len(private_key) not in (32, 64):
            raise ValueError("Private key must contain 32 or 64 bytes")
        seed = private_key[:32]
        keypair = cls(seed)
        if len(private_key) == 64 and private_key[32:] != keypair.public_key._bytes:
            raise ValueError("Private key public-key bytes do not match its seed")
        return keypair

    @classmethod
    def from_file(cls, file_path: str | Path) -> Keypair:
        with Path(file_path).expanduser().open(encoding="utf-8") as keypair_file:
            data = json.load(keypair_file)

        if not isinstance(data, list):
            raise ValueError("Keypair file must contain a JSON byte array")
        return cls.from_private_key(data)
