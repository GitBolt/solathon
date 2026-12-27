from __future__ import annotations

import os
from collections.abc import Sequence

from .core.base58 import ALPHABET, b58decode, b58encode, b58encode_str
from .core.ed25519 import (
    MAX_SEED_LENGTH,
    MAX_SEEDS,
    create_program_address_bytes,
    create_with_seed_bytes,
    find_program_address_bytes,
    is_on_curve,
)

_ZERO_BYTES = bytes(32)
_MAX_U256 = (1 << 256) - 1
_MAX_BASE58_LENGTH = 44  # longest Base58 text that can encode 32 bytes
_ADDRESS_HINT = "an address is 32 to 44 base58 characters"


def _invalid_character_message(value: str) -> str:
    position, character = next(
        (index, char) for index, char in enumerate(value, 1) if char not in ALPHABET
    )
    return (
        f"Invalid public key: {character!r} at position {position} is not a base58 "
        f"character (0, O, I and l are not used); {_ADDRESS_HINT}"
    )


class PublicKey:
    """An immutable, high-performance pure-Python Solana public key (32 bytes)."""

    LENGTH = 32
    MAX_SEED_LENGTH = MAX_SEED_LENGTH
    MAX_SEEDS = MAX_SEEDS

    __slots__ = ("_bytes", "_str", "_hash")

    def __init__(
        self,
        value: bytes | bytearray | memoryview | int | str | Sequence[int] | PublicKey,
    ) -> None:
        if type(value) is bytes:
            if len(value) != 32:
                raise ValueError(
                    f"Invalid public key: expected 32 bytes, got {len(value)}"
                )
            self._bytes: bytes = value
            self._str: str | None = None
            self._hash: int | None = None
            return

        if isinstance(value, PublicKey):
            self._bytes = value._bytes
            self._str = value._str
            self._hash = value._hash
            return

        if isinstance(value, bool):
            raise TypeError("Public key cannot be a boolean")

        if isinstance(value, str):
            # Decoding is quadratic, so bound untrusted text before decoding it.
            if len(value) > _MAX_BASE58_LENGTH:
                raise ValueError(
                    f"Invalid public key: Base58 text is too long ({len(value)} "
                    f"characters); {_ADDRESS_HINT}"
                )
            try:
                raw = b58decode(value)
            except ValueError:
                raise ValueError(_invalid_character_message(value)) from None
            if len(raw) != 32:
                raise ValueError(
                    f"Invalid public key: expected 32 bytes, got {len(raw)}; "
                    f"{_ADDRESS_HINT}"
                )
            self._bytes = raw
            self._str = value
            self._hash = None
            return

        if isinstance(value, int):
            if not 0 <= value <= _MAX_U256:
                raise ValueError("Public key integer is out of range")
            self._bytes = value.to_bytes(32, "big")
            self._str = None
            self._hash = None
            return

        try:
            raw = bytes(value)
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid public key") from error

        if len(raw) != 32:
            raise ValueError(f"Invalid public key: expected 32 bytes, got {len(raw)}")
        self._bytes = raw
        self._str = None
        self._hash = None

    @classmethod
    def _from_trusted_bytes(cls, raw: bytes) -> PublicKey:
        """Fast internal constructor bypassing validation for trusted 32-byte buffers."""
        obj = cls.__new__(cls)
        obj._bytes = raw
        obj._str = None
        obj._hash = None
        return obj

    @classmethod
    def default(cls) -> PublicKey:
        """Return the all-zero System Program public key (``1111...1111``)."""
        return cls._from_trusted_bytes(_ZERO_BYTES)

    @classmethod
    def from_bytes(cls, data: bytes | bytearray | memoryview) -> PublicKey:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("Public key bytes must be bytes-like")
        raw = bytes(data) if type(data) is not bytes else data
        if len(raw) != 32:
            raise ValueError(f"Invalid public key: expected 32 bytes, got {len(raw)}")
        return cls._from_trusted_bytes(raw)

    @classmethod
    def from_string(cls, value: str) -> PublicKey:
        if not isinstance(value, str):
            raise TypeError("Public key string must be a str")
        return cls(value)

    @classmethod
    def new_unique(cls) -> PublicKey:
        """Generate a random 32-byte public key (useful for references and tests)."""
        return cls._from_trusted_bytes(os.urandom(32))

    @property
    def byte_value(self) -> bytes:
        """The immutable 32-byte public-key value."""
        return self._bytes

    def __bytes__(self) -> bytes:
        return self._bytes

    def __repr__(self) -> str:
        return f"PublicKey('{self}')"

    def __str__(self) -> str:
        cached = self._str
        if cached is None:
            cached = b58encode_str(self._bytes)
            self._str = cached
        return cached

    def __eq__(self, other: object) -> bool:
        if isinstance(other, PublicKey):
            return self._bytes == other._bytes
        return NotImplemented

    def __lt__(self, other: object) -> bool:
        if isinstance(other, PublicKey):
            return self._bytes < other._bytes
        return NotImplemented

    def __le__(self, other: object) -> bool:
        if isinstance(other, PublicKey):
            return self._bytes <= other._bytes
        return NotImplemented

    def __reduce__(self) -> tuple[type[PublicKey], tuple[bytes]]:
        # Never pickle the cached hash: bytes hashing is salted per process.
        return type(self), (self._bytes,)

    def __hash__(self) -> int:
        cached = self._hash
        if cached is None:
            cached = hash(self._bytes)
            self._hash = cached
        return cached

    def base58_encode(self) -> bytes:
        """Return the Base58 representation as ASCII bytes."""
        cached = self._str
        if cached is not None:
            return cached.encode("ascii")
        return b58encode(self._bytes)

    def is_on_curve(self) -> bool:
        """Return True if this 32-byte key decompresses onto the Ed25519 curve."""
        return is_on_curve(self._bytes)

    @classmethod
    def create_with_seed(
        cls,
        base_public_key: PublicKey,
        seed: str,
        program_id: PublicKey,
    ) -> PublicKey:
        if not isinstance(base_public_key, PublicKey) or not isinstance(
            program_id, PublicKey
        ):
            raise TypeError("base_public_key and program_id must be PublicKey objects")
        if not isinstance(seed, str):
            raise TypeError("seed must be a string")
        seed_bytes = seed.encode("utf-8")
        if len(seed_bytes) > cls.MAX_SEED_LENGTH:
            raise ValueError("Seed length cannot exceed 32 bytes")
        if (
            len(program_id._bytes) >= 21
            and program_id._bytes[-21:] == b"ProgramDerivedAddress"
        ):
            raise ValueError("Program ID cannot end with PDA marker")
        return cls._from_trusted_bytes(
            create_with_seed_bytes(
                base_public_key._bytes, seed_bytes, program_id._bytes
            )
        )

    @classmethod
    def create_program_address(
        cls,
        seeds: Sequence[bytes | bytearray | memoryview],
        program_id: PublicKey,
    ) -> PublicKey:
        if not isinstance(program_id, PublicKey):
            raise TypeError("program_id must be a PublicKey")
        normalized = cls._validate_seeds(seeds)
        return cls._from_trusted_bytes(
            create_program_address_bytes(normalized, program_id._bytes)
        )

    @classmethod
    def find_program_address(
        cls,
        seeds: Sequence[bytes | bytearray | memoryview],
        program_id: PublicKey,
    ) -> tuple[PublicKey, int]:
        if not isinstance(program_id, PublicKey):
            raise TypeError("program_id must be a PublicKey")
        normalized = cls._validate_seeds(seeds)
        if len(normalized) >= cls.MAX_SEEDS:
            raise ValueError("A program address search can use at most 15 seeds")
        raw, bump = find_program_address_bytes(normalized, program_id._bytes)
        return cls._from_trusted_bytes(raw), bump

    @classmethod
    def _validate_seeds(
        cls, seeds: Sequence[bytes | bytearray | memoryview]
    ) -> list[bytes]:
        if isinstance(seeds, (bytes, bytearray, str)):
            raise TypeError("seeds must be a sequence of byte strings")
        normalized: list[bytes] = []
        for seed in seeds:
            if not isinstance(seed, (bytes, bytearray, memoryview)):
                raise TypeError("each seed must be bytes-like")
            raw = bytes(seed) if type(seed) is not bytes else seed
            if len(raw) > cls.MAX_SEED_LENGTH:
                raise ValueError("Seed length cannot exceed 32 bytes")
            normalized.append(raw)
        if len(normalized) > cls.MAX_SEEDS:
            raise ValueError("A program address can use at most 16 seeds")
        return normalized


PublicKeyLike = PublicKey | str | bytes
