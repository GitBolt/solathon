from __future__ import annotations

import json
from hmac import compare_digest
from pathlib import Path

from nacl.public import PrivateKey as NaclPrivateKey
from nacl.signing import SignedMessage, SigningKey

from .core.base58 import b58decode, b58encode, b58encode_str
from .publickey import PublicKey
from .signature import Signature, _message_bytes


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
            return compare_digest(self._byte_value, other._byte_value)
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._byte_value)

    def base58_encode(self) -> bytes:
        return b58encode(self._byte_value)


class Keypair:
    """High-performance Ed25519 Solana keypair with zero Rust dependencies."""

    __slots__ = ("_key_pair", "_public_key", "_private_key")

    def __init__(
        self,
        value: SigningKey | NaclPrivateKey | bytes | None = None,
    ) -> None:
        if value is None:
            self._key_pair = SigningKey.generate()
        elif isinstance(value, SigningKey):
            self._key_pair = value
        elif isinstance(value, NaclPrivateKey):
            self._key_pair = SigningKey(bytes(value))
        elif isinstance(value, bytes) and len(value) == 32:
            self._key_pair = SigningKey(value)
        else:
            raise ValueError(
                "Keypair initialization value must be a 32-byte seed or a "
                "PyNaCl SigningKey/PrivateKey object"
            )
        verify_key = bytes(self._key_pair.verify_key)
        self._public_key = PublicKey._from_trusted_bytes(verify_key)
        self._private_key = PrivateKey(bytes(self._key_pair) + verify_key)

    @property
    def key_pair(self) -> SigningKey:
        """The underlying PyNaCl signing key (read-only)."""
        return self._key_pair

    @property
    def public_key(self) -> PublicKey:
        """The wallet address (read-only)."""
        return self._public_key

    @property
    def private_key(self) -> PrivateKey:
        """The 64-byte secret key (read-only, redacted when printed)."""
        return self._private_key

    def sign(self, message: str | bytes) -> SignedMessage:
        """Sign a message and return a PyNaCl ``SignedMessage`` (with ``.signature``)."""
        return self._key_pair.sign(_message_bytes(message))

    def sign_message(self, message: bytes | str) -> Signature:
        """Sign a message and return a typed :class:`Signature`.

        A ``str`` is encoded as UTF-8 and bytes-like values are signed as they
        are; :meth:`Signature.verify` applies the same rule.
        """
        return Signature._from_trusted_bytes(self.sign(message).signature)

    def secret(self) -> bytes:
        """Return the 32-byte Ed25519 secret seed."""
        return bytes(self._key_pair)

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
            return self._private_key == other._private_key
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._public_key)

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
            except (TypeError, ValueError):
                raise ValueError("Private key list must contain byte values") from None
        elif isinstance(private_key, str):
            try:
                private_key = b58decode(private_key)
            except ValueError:
                raise ValueError("Private key must be valid base58") from None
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
    def from_mnemonic(
        cls,
        mnemonic: str,
        passphrase: str = "",
        *,
        account: int = 0,
        path: str | None = None,
    ) -> Keypair:
        """Derive a wallet keypair from a BIP-39 seed phrase.

        With the defaults this is the first account Phantom, Solflare,
        Backpack and Ledger Live show for the phrase (``m/44'/501'/0'/0'``).

        Args:
            mnemonic: 12 to 24 BIP-39 English words.
            passphrase: Optional BIP-39 passphrase.
            account: Wallet account index (0 is the first account).
            path: Explicit derivation path, overriding ``account``.

        Example:
            >>> from solathon.mnemonic import generate_mnemonic
            >>> wallet = Keypair.from_mnemonic(generate_mnemonic())
            >>> second = Keypair.from_mnemonic(phrase, account=1)

        For a phrase printed by ``solana-keygen new`` use
        :meth:`from_seed_phrase_and_passphrase` instead.
        """
        from .mnemonic import keypair_from_mnemonic

        return keypair_from_mnemonic(mnemonic, passphrase, account=account, path=path)

    @classmethod
    def from_seed_phrase_and_passphrase(
        cls, seed_phrase: str, passphrase: str = ""
    ) -> Keypair:
        """Recreate a ``solana-keygen new`` keypair from its seed phrase.

        The Solana CLI applies no HD derivation by default, so this differs
        from :meth:`from_mnemonic`. It returns the same key as the solders
        method of the same name: both use the phrase and passphrase exactly as
        given, so stray whitespace or different Unicode forms change the key.
        """
        from .mnemonic import keypair_from_seed_phrase

        return keypair_from_seed_phrase(seed_phrase, passphrase)

    @classmethod
    def from_env(cls, name: str = "SOLANA_PRIVATE_KEY") -> Keypair:
        """Load a keypair from an environment variable.

        The variable may hold a base58 secret key (what Phantom exports), a
        JSON byte array (the Solana CLI format), or the path of a keypair
        JSON file. This keeps secrets out of source code.

        Args:
            name: Environment variable to read.

        Raises:
            KeyError: The variable is not set.
            ValueError: Its value is not a recognizable secret key.

        Example:
            >>> wallet = Keypair.from_env()                 # SOLANA_PRIVATE_KEY
            >>> wallet = Keypair.from_env("PAYER_KEYPAIR")
        """
        import os

        value = os.environ.get(name, "").strip()
        if not value:
            raise KeyError(
                f"Environment variable {name} is not set. Set it to a base58 "
                "secret key, a JSON byte array, or a keypair file path."
            )
        keypair = cls._from_env_value(value)
        if keypair is None:
            # Raised outside any handler so that neither the message nor a
            # chained exception can carry the value: it is secret material.
            raise ValueError(
                f"{name} is not a base58 secret key, a JSON byte array, or the "
                "path of a readable keypair file"
            )
        return keypair

    @classmethod
    def _from_env_value(cls, value: str) -> Keypair | None:
        """Parse a :meth:`from_env` value, returning ``None`` when it is invalid."""
        try:
            is_file = Path(value).expanduser().is_file()
        except (OSError, RuntimeError, ValueError):
            is_file = False
        try:
            if is_file:
                return cls.from_file(value)
            if value.startswith("["):
                return cls.from_private_key(json.loads(value))
            return cls.from_private_key(value)
        except (OSError, RecursionError, TypeError, ValueError):
            return None

    @classmethod
    def from_bytes(cls, raw: bytes | bytearray | list[int]) -> Keypair:
        """Create a keypair from 64 secret-key bytes (or a 32-byte seed).

        Alias of :meth:`from_private_key`, named as in solders.
        """
        return cls.from_private_key(raw)

    def pubkey(self) -> PublicKey:
        """Return the public key. Same as the ``public_key`` attribute.

        Provided because solders spells it ``keypair.pubkey()``.
        """
        return self.public_key

    @classmethod
    def from_file(cls, file_path: str | Path) -> Keypair:
        with Path(file_path).expanduser().open(encoding="utf-8") as keypair_file:
            data = json.load(keypair_file)

        if not isinstance(data, list):
            raise ValueError("Keypair file must contain a JSON byte array")
        return cls.from_private_key(data)
