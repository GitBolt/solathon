"""BIP-39 seed phrases and SLIP-0010 Ed25519 HD derivation in pure Python.

This module turns a wallet seed phrase into Solana keypairs the same way
Phantom, Solflare, Backpack, Ledger and the Solana CLI do, with no native
dependencies (only :mod:`hashlib` and :mod:`hmac` from the standard library).

Quick reference::

    from solathon import Keypair
    from solathon.mnemonic import generate_mnemonic

    phrase = generate_mnemonic()                 # 12 words, 128 bits of entropy
    wallet = Keypair.from_mnemonic(phrase)       # m/44'/501'/0'/0' (Phantom #1)
    second = Keypair.from_mnemonic(phrase, account=1)   # m/44'/501'/1'/0'
    cli = Keypair.from_seed_phrase_and_passphrase(phrase)   # `solana-keygen new`

Derivation paths used in the Solana ecosystem:

==========================  ====================================================
``m/44'/501'/{n}'/0'``      Phantom, Solflare, Backpack, Ledger Live (default)
``m/44'/501'/{n}'``         Older Ledger / Sollet style (pass it as ``path=``)
``m/44'/501'``              Solana CLI ``prompt://`` signer URI with no ``?key=``
no derivation               ``solana-keygen new`` / ``solana-keygen recover``:
                            the first 32 bytes of the BIP-39 seed are the key
                            (:func:`keypair_from_seed_phrase`)
==========================  ====================================================

Only hardened derivation exists for Ed25519 under SLIP-0010, so every path
segment is hardened whether or not it carries the ``'`` marker.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .keypair import Keypair

__all__ = [
    "DEFAULT_DERIVATION_PATH",
    "derivation_path",
    "derive_ed25519_seed",
    "entropy_to_mnemonic",
    "generate_mnemonic",
    "is_valid_mnemonic",
    "keypair_from_mnemonic",
    "keypair_from_seed_phrase",
    "mnemonic_to_entropy",
    "mnemonic_to_seed",
]

DEFAULT_DERIVATION_PATH = "m/44'/501'/0'/0'"
"""The first account of Phantom, Solflare, Backpack and Ledger Live."""

_HARDENED = 0x80000000
_ED25519_CURVE = b"ed25519 seed"
_WORD_COUNT_TO_ENTROPY_BYTES = {12: 16, 15: 20, 18: 24, 21: 28, 24: 32}
_ENTROPY_BYTES_TO_WORD_COUNT = {
    size: count for count, size in _WORD_COUNT_TO_ENTROPY_BYTES.items()
}

_word_index: dict[str, int] | None = None


def _wordlist() -> tuple[str, ...]:
    from ._bip39_english import WORDS

    return WORDS


def _index() -> dict[str, int]:
    global _word_index
    if _word_index is None:
        _word_index = {word: position for position, word in enumerate(_wordlist())}
    return _word_index


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKD", text)


def _split(mnemonic: str) -> list[str]:
    if not isinstance(mnemonic, str):
        raise TypeError("mnemonic must be a string of space-separated words")
    return _normalize(mnemonic).lower().split()


def _secret_bytes(value: bytes | bytearray | memoryview, name: str) -> bytes:
    # bytes(16) is sixteen zero bytes: an int here would make a public wallet.
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(f"{name} must be bytes-like")
    return bytes(value)


def _stretch(phrase: str, passphrase: str) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha512",
        phrase.encode("utf-8"),
        b"mnemonic" + passphrase.encode("utf-8"),
        2048,
        64,
    )


def entropy_to_mnemonic(entropy: bytes | bytearray | memoryview) -> str:
    """Encode 16, 20, 24, 28 or 32 bytes of entropy as a BIP-39 English phrase.

    Example:
        >>> entropy_to_mnemonic(bytes(16))
        'abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about'
    """
    raw = _secret_bytes(entropy, "entropy")
    if len(raw) not in _ENTROPY_BYTES_TO_WORD_COUNT:
        raise ValueError(
            "entropy must be 16, 20, 24, 28 or 32 bytes "
            f"(12, 15, 18, 21 or 24 words); got {len(raw)} bytes"
        )
    checksum_bits = len(raw) // 4
    checksum = hashlib.sha256(raw).digest()[0] >> (8 - checksum_bits)
    value = (int.from_bytes(raw, "big") << checksum_bits) | checksum
    words = _wordlist()
    count = _ENTROPY_BYTES_TO_WORD_COUNT[len(raw)]
    return " ".join(
        words[(value >> (11 * (count - 1 - position))) & 0x7FF]
        for position in range(count)
    )


def mnemonic_to_entropy(mnemonic: str) -> bytes:
    """Decode a BIP-39 English phrase to its entropy, verifying the checksum.

    Raises:
        ValueError: The word count is not 12/15/18/21/24, a word is not in the
            BIP-39 English wordlist, or the checksum does not match (usually a
            typo or two words swapped).
    """
    words = _split(mnemonic)
    if len(words) not in _WORD_COUNT_TO_ENTROPY_BYTES:
        raise ValueError(
            f"mnemonic must have 12, 15, 18, 21 or 24 words; got {len(words)}"
        )
    index = _index()
    value = 0
    for position, word in enumerate(words, start=1):
        word_value = index.get(word)
        if word_value is None:
            # Never echo the word itself: it is secret material.
            raise ValueError(
                f"mnemonic word {position} is not in the BIP-39 English wordlist"
            )
        value = (value << 11) | word_value
    entropy_size = _WORD_COUNT_TO_ENTROPY_BYTES[len(words)]
    checksum_bits = entropy_size // 4
    entropy = (value >> checksum_bits).to_bytes(entropy_size, "big")
    expected = hashlib.sha256(entropy).digest()[0] >> (8 - checksum_bits)
    if value & ((1 << checksum_bits) - 1) != expected:
        raise ValueError(
            "mnemonic checksum is invalid: check for a mistyped or misplaced word"
        )
    return entropy


def is_valid_mnemonic(mnemonic: str) -> bool:
    """Return ``True`` when ``mnemonic`` is a checksum-valid BIP-39 English phrase."""
    try:
        mnemonic_to_entropy(mnemonic)
    except (TypeError, ValueError):
        return False
    return True


def generate_mnemonic(word_count: int = 12) -> str:
    """Generate a new BIP-39 English seed phrase from the OS secure RNG.

    Args:
        word_count: 12 (128-bit, the wallet default), 15, 18, 21 or 24 (256-bit).

    Returns:
        A space-separated phrase. Treat it like a private key: anyone who has
        it controls every account derived from it.

    Example:
        >>> phrase = generate_mnemonic(24)
        >>> len(phrase.split())
        24
    """
    if isinstance(word_count, bool) or word_count not in _WORD_COUNT_TO_ENTROPY_BYTES:
        raise ValueError("word_count must be 12, 15, 18, 21 or 24")
    return entropy_to_mnemonic(
        secrets.token_bytes(_WORD_COUNT_TO_ENTROPY_BYTES[word_count])
    )


def mnemonic_to_seed(
    mnemonic: str,
    passphrase: str = "",
    *,
    validate: bool = True,
) -> bytes:
    """Stretch a seed phrase into the 64-byte BIP-39 seed.

    Uses PBKDF2-HMAC-SHA512 with 2048 rounds and the salt
    ``"mnemonic" + passphrase``, both NFKD-normalized as BIP-39 specifies.

    Beyond the specification, the phrase is cleaned up the way wallets treat
    typed input: surrounding and repeated whitespace is collapsed to single
    spaces and, when ``validate`` is on, words are lowercased. Use
    :func:`keypair_from_seed_phrase` when the exact text must be preserved.

    Args:
        mnemonic: The seed phrase.
        passphrase: Optional BIP-39 passphrase (the "25th word"). A different
            passphrase yields a completely different wallet.
        validate: Verify wordlist membership and checksum first. Pass
            ``False`` only for phrases from a non-English wordlist or legacy
            tools that skipped the checksum.
    """
    if not isinstance(passphrase, str):
        raise TypeError("passphrase must be a string")
    if validate:
        mnemonic_to_entropy(mnemonic)
        phrase = " ".join(_split(mnemonic))
    else:
        if not isinstance(mnemonic, str):
            raise TypeError("mnemonic must be a string of space-separated words")
        phrase = " ".join(_normalize(mnemonic).split())
    return _stretch(phrase, _normalize(passphrase))


def derivation_path(account: int = 0, change: int | None = 0) -> str:
    """Build a Solana BIP-44 path: ``m/44'/501'/{account}'/{change}'``.

    Args:
        account: Wallet account index. ``0`` is the first account a wallet
            shows, ``1`` the second, and so on.
        change: Fourth path level. ``0`` matches Phantom/Solflare/Backpack;
            ``None`` drops the level for the older ``m/44'/501'/{account}'``
            scheme.
    """
    _check_index(account, "account")
    if change is None:
        return f"m/44'/501'/{account}'"
    _check_index(change, "change")
    return f"m/44'/501'/{account}'/{change}'"


def _check_index(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if not 0 <= value < _HARDENED:
        raise ValueError(f"{name} must be between 0 and 2**31 - 1")


def _parse_path(path: str) -> list[int]:
    if not isinstance(path, str):
        raise TypeError("derivation path must be a string such as \"m/44'/501'/0'/0'\"")
    segments = path.strip().split("/")
    if not segments or segments[0] not in ("m", "M"):
        raise ValueError(
            "derivation path must start with 'm/', for example "
            f"{DEFAULT_DERIVATION_PATH!r}"
        )
    indexes: list[int] = []
    # Never echo the path: a phrase may have been passed here by mistake.
    for position, segment in enumerate(segments[1:], start=1):
        digits = segment[:-1] if segment[-1:] in ("'", "h", "H") else segment
        if not digits.isascii() or not digits.isdigit():
            raise ValueError(
                f"derivation path segment {position} is not a number; expected a "
                f"path such as {DEFAULT_DERIVATION_PATH!r}"
            )
        index = int(digits) if len(digits) <= 20 else _HARDENED
        if index >= _HARDENED:
            raise ValueError(
                f"derivation path segment {position} must be below 2**31; expected "
                f"a path such as {DEFAULT_DERIVATION_PATH!r}"
            )
        indexes.append(index)
    return indexes


def derive_ed25519_seed(
    seed: bytes | bytearray | memoryview,
    path: str = DEFAULT_DERIVATION_PATH,
) -> bytes:
    """Derive a 32-byte Ed25519 private seed from a BIP-39 seed (SLIP-0010).

    Args:
        seed: The 64-byte output of :func:`mnemonic_to_seed` (16 to 64 bytes
            are accepted, as SLIP-0010 allows).
        path: A BIP-32 style path. Every level is derived hardened, because
            SLIP-0010 defines no non-hardened derivation for Ed25519.

    Returns:
        32 bytes suitable for :meth:`solathon.Keypair.from_seed`.
    """
    raw = _secret_bytes(seed, "seed")
    if not 16 <= len(raw) <= 64:
        raise ValueError("seed must be between 16 and 64 bytes")
    digest = hmac.new(_ED25519_CURVE, raw, hashlib.sha512).digest()
    key, chain_code = digest[:32], digest[32:]
    for index in _parse_path(path):
        data = b"\x00" + key + (index | _HARDENED).to_bytes(4, "big")
        digest = hmac.new(chain_code, data, hashlib.sha512).digest()
        key, chain_code = digest[:32], digest[32:]
    return key


def keypair_from_mnemonic(
    mnemonic: str,
    passphrase: str = "",
    *,
    account: int = 0,
    path: str | None = None,
    validate: bool = True,
) -> Keypair:
    """Derive a wallet keypair from a seed phrase (BIP-39 + SLIP-0010).

    With the defaults this returns the same first account that Phantom,
    Solflare, Backpack and Ledger Live show for the phrase.

    Args:
        mnemonic: BIP-39 English seed phrase (12 to 24 words).
        passphrase: Optional BIP-39 passphrase.
        account: Account index for the standard ``m/44'/501'/{account}'/0'``
            path. Ignored when ``path`` is given.
        path: An explicit derivation path, for example ``"m/44'/501'/0'"``.
        validate: Verify the wordlist and checksum before deriving.

    Example:
        >>> phrase = (
        ...     "abandon abandon abandon abandon abandon abandon "
        ...     "abandon abandon abandon abandon abandon about"
        ... )
        >>> str(keypair_from_mnemonic(phrase).public_key)
        'HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk'
        >>> str(keypair_from_mnemonic(phrase, account=1).public_key)
        'Hh8QwFUA6MtVu1qAoq12ucvFHNwCcVTV7hpWjeY1Hztb'

    See also:
        :func:`keypair_from_seed_phrase` for keys made by ``solana-keygen new``.
    """
    from .keypair import Keypair

    seed = mnemonic_to_seed(mnemonic, passphrase, validate=validate)
    if path is None:
        path = derivation_path(account)
    return Keypair.from_seed(derive_ed25519_seed(seed, path))


def keypair_from_seed_phrase(
    seed_phrase: str,
    passphrase: str = "",
    *,
    validate: bool = False,
) -> Keypair:
    """Recreate a ``solana-keygen new`` / ``solana-keygen recover`` keypair.

    The Solana CLI does no HD derivation by default: the keypair seed is the
    first 32 bytes of the BIP-39 seed. This is also what
    ``solders.keypair.Keypair.from_seed_phrase_and_passphrase`` computes. Use
    :func:`keypair_from_mnemonic` for browser and hardware wallet accounts.

    Like both of those tools, the phrase and passphrase are used byte for byte,
    without Unicode normalization or whitespace cleanup.

    Args:
        seed_phrase: The phrase printed by ``solana-keygen new``.
        passphrase: Optional BIP-39 passphrase.
        validate: Verify the wordlist and checksum first. Off by default
            because the CLI accepts any phrase.

    Example:
        >>> phrase = (
        ...     "abandon abandon abandon abandon abandon abandon "
        ...     "abandon abandon abandon abandon abandon about"
        ... )
        >>> str(keypair_from_seed_phrase(phrase).public_key)
        'EHqmfkN89RJ7Y33CXM6uCzhVeuywHoJXZZLszBHHZy7o'
    """
    from .keypair import Keypair

    if not isinstance(seed_phrase, str):
        raise TypeError("seed_phrase must be a string of space-separated words")
    if not isinstance(passphrase, str):
        raise TypeError("passphrase must be a string")
    if validate:
        mnemonic_to_entropy(seed_phrase)
    return Keypair.from_seed(_stretch(seed_phrase, passphrase)[:32])
