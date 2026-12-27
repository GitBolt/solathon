"""Off-chain message signing and Sign-In With Solana, for wallet-login backends.

Three ways a wallet can prove who it is, without a transaction:

* **Sign-In With Solana**: send a :class:`SignInInput` to the wallet's ``signIn``
  and check the answer with :func:`verify_sign_in`. Prefer this for logins.
* **Plain wallet messages**: check what a wallet's ``signMessage`` returned with
  :func:`verify_wallet_signature`.
* **Off-chain messages**: the envelope used by ``solana sign-offchain-message``.
  See :func:`sign_offchain_message` and :func:`verify_offchain_message`.

Example:
    A login backend, start to finish::

        # 1. Create the request, store it in the session, send it to the browser.
        request = SignInInput(
            domain="example.com",
            statement="Log in to Example",
            nonce=secrets.token_hex(16),
            issued_at="2026-01-01T00:00:00Z",
            expiration_time="2026-01-01T00:05:00Z",
        )
        payload = request.to_dict()  # pass to wallet.signIn(payload)

        # 2. Check what the wallet returned, then delete the stored request.
        result = verify_sign_in(request, signed_message, signature, public_key)
        if not result.ok:
            raise PermissionError(result.detail)
        user = result.sign_in.address
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Literal

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .core.base58 import b58decode
from .keypair import Keypair
from .publickey import PublicKey, PublicKeyLike
from .signature import Signature

SIGNING_DOMAIN = b"\xffsolana offchain"
"""The 16 bytes that start every off-chain message, so none is a transaction."""

OffchainLayout = Literal["cli", "v0", "v1"]
"""Byte layout of an off-chain message. See :func:`encode_offchain_message`."""

SignatureLike = bytes | bytearray | memoryview | str | Signature

_LAYOUTS = ("cli", "v0", "v1")
_KEY_LENGTH = 32
_SIGNATURE_LENGTH = 64
_MAX_LEDGER_BYTES = 1232
_MAX_BYTES = 0xFFFF
_CLI_PREAMBLE_LENGTH = 20


class OffchainMessageFormat(IntEnum):
    """Text format byte of a version 0 off-chain message.

    The limits cover the whole message with its preamble. In the ``"cli"`` layout
    that leaves 1212 bytes of text for the first two and 65515 for the third.

    Example:
        >>> int(OffchainMessageFormat.LIMITED_UTF8)
        1
    """

    RESTRICTED_ASCII = 0
    """Characters 0x20 to 0x7e only, at most 1232 bytes in total."""
    LIMITED_UTF8 = 1
    """UTF-8, at most 1232 bytes in total."""
    EXTENDED_UTF8 = 2
    """UTF-8, at most 65535 bytes in total. Hardware wallets cannot sign it."""


@dataclass(frozen=True, slots=True)
class OffchainMessage:
    """A decoded off-chain message.

    Attributes:
        layout: ``"cli"``, ``"v0"`` or ``"v1"``.
        message: The text that was signed.
        format: Text format, or ``None`` for ``"v1"``, which has none.
        signers: Accounts that must sign. Empty for ``"cli"``, which names none.
        application_domain: 32 bytes naming the application, ``"v0"`` only.

    Example:
        >>> decode_offchain_message(encode_offchain_message("hi")).message
        'hi'
    """

    layout: OffchainLayout
    message: str
    format: OffchainMessageFormat | None = None
    signers: tuple[PublicKey, ...] = ()
    application_domain: bytes | None = None


# ============================================================================
# Off-chain messages
# ============================================================================


def _message_bytes(message: str | bytes) -> bytes:
    if isinstance(message, str):
        return message.encode("utf-8")
    if isinstance(message, (bytes, bytearray, memoryview)):
        return bytes(message)
    raise TypeError("message must be str or bytes")


def _public_key(value: PublicKeyLike) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def _check_text(body: bytes) -> str:
    if not body:
        raise ValueError("Off-chain message cannot be empty")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("Off-chain message must be valid UTF-8") from error


def _is_printable_ascii(body: bytes) -> bool:
    return all(0x20 <= byte <= 0x7E for byte in body)


def _check_format(message_format: int, body: bytes, total: int) -> None:
    extended = message_format == OffchainMessageFormat.EXTENDED_UTF8
    limit = _MAX_BYTES if extended else _MAX_LEDGER_BYTES
    if total > limit:
        raise ValueError(
            f"Off-chain message is {total} bytes with its preamble; "
            f"format {int(message_format)} allows {limit}"
        )
    if (
        message_format == OffchainMessageFormat.RESTRICTED_ASCII
        and not _is_printable_ascii(body)
    ):
        raise ValueError("Format 0 allows only printable ASCII characters")


def _select_format(body: bytes, total: int) -> OffchainMessageFormat:
    if total > _MAX_LEDGER_BYTES:
        return OffchainMessageFormat.EXTENDED_UTF8
    if _is_printable_ascii(body):
        return OffchainMessageFormat.RESTRICTED_ASCII
    return OffchainMessageFormat.LIMITED_UTF8


def encode_offchain_message(
    message: str | bytes,
    *,
    layout: OffchainLayout = "cli",
    signers: Sequence[PublicKeyLike] = (),
    application_domain: PublicKeyLike | None = None,
    message_format: OffchainMessageFormat | int | None = None,
) -> bytes:
    """Build the exact bytes that get signed for an off-chain message.

    Three layouts exist. All start with ``b"\\xffsolana offchain"`` and a version
    byte, and they are not interchangeable:

    * ``"cli"`` (version 0): format, length, text. This is what the Solana CLI and
      the Rust ``solana-offchain-message`` crate produce. It names no signer.
    * ``"v0"`` (version 0): application domain, format, signers, length, text. This
      is version 0 as the specification describes it and as
      ``@solana/offchain-messages`` produces it.
    * ``"v1"`` (version 1): signers, text. The specification's current format, also
      produced by ``@solana/offchain-messages``.

    Args:
        message: The text, as ``str`` or UTF-8 bytes. It cannot be empty.
        layout: ``"cli"``, ``"v0"`` or ``"v1"``.
        signers: Accounts that must sign. Required for ``"v0"`` and ``"v1"``, not
            allowed for ``"cli"``. ``"v1"`` sorts them, as its format requires.
        application_domain: 32 bytes (or base58) naming your application, for
            ``"v0"`` only. Defaults to zeros.
        message_format: Version 0 text format. By default the smallest one that
            fits is chosen, as the Solana CLI does. Not allowed for ``"v1"``.

    Returns:
        The bytes to sign.

    Raises:
        ValueError: If the text is empty, too long, not UTF-8 or not allowed by
            ``message_format``, or an argument does not apply to ``layout``.

    Example:
        >>> encode_offchain_message("Test Message")
        b'\\xffsolana offchain\\x00\\x00\\x0c\\x00Test Message'
    """
    if layout not in _LAYOUTS:
        raise ValueError(f"layout must be one of {_LAYOUTS}")
    body = _message_bytes(message)
    _check_text(body)
    keys = [_public_key(signer)._bytes for signer in signers]
    if layout == "cli":
        if keys:
            raise ValueError('The "cli" layout has no signer list')
    else:
        if not 1 <= len(keys) <= 255:
            raise ValueError(f'The "{layout}" layout needs between 1 and 255 signers')
        if layout == "v1":
            keys.sort()
            if len(set(keys)) != len(keys):
                raise ValueError("signers cannot contain duplicates")
    if application_domain is not None and layout != "v0":
        raise ValueError('Only the "v0" layout has an application domain')

    if layout == "v1":
        if message_format is not None:
            raise ValueError('The "v1" layout has no message format')
        return b"".join((SIGNING_DOMAIN, b"\x01", bytes([len(keys)]), *keys, body))

    total = _CLI_PREAMBLE_LENGTH + len(body)
    if layout == "v0":
        total += _KEY_LENGTH + 1 + _KEY_LENGTH * len(keys)
    chosen = (
        _select_format(body, total)
        if message_format is None
        else OffchainMessageFormat(message_format)
    )
    _check_format(chosen, body, total)
    parts = [SIGNING_DOMAIN, b"\x00"]
    if layout == "v0":
        domain = (
            bytes(_KEY_LENGTH)
            if application_domain is None
            else _public_key(application_domain)._bytes
        )
        parts += [domain, bytes([chosen, len(keys)]), *keys]
    else:
        parts.append(bytes([chosen]))
    parts += [len(body).to_bytes(2, "little"), body]
    return b"".join(parts)


def _take(data: bytes, start: int, length: int) -> bytes:
    if start + length > len(data):
        raise ValueError("Off-chain message ended early")
    return data[start : start + length]


def _split_keys(data: bytes, start: int) -> tuple[tuple[PublicKey, ...], int]:
    count = _take(data, start, 1)[0]
    if not count:
        raise ValueError("Off-chain message has no signers")
    raw = _take(data, start + 1, count * _KEY_LENGTH)
    keys = tuple(
        PublicKey(raw[pos : pos + _KEY_LENGTH])
        for pos in range(0, len(raw), _KEY_LENGTH)
    )
    return keys, start + 1 + len(raw)


def _decode_v0_text(data: bytes, message_format: int, start: int) -> str:
    length = int.from_bytes(_take(data, start, 2), "little")
    body = data[start + 2 :]
    if len(body) != length:
        raise ValueError("Off-chain message length does not match its text")
    text = _check_text(body)
    _check_format(message_format, body, len(data))
    return text


def _decode_layout(data: bytes, layout: str) -> OffchainMessage:
    position = len(SIGNING_DOMAIN) + 1
    if layout == "v1":
        keys, position = _split_keys(data, position)
        raw = [key._bytes for key in keys]
        if any(a >= b for a, b in zip(raw, raw[1:], strict=False)):
            raise ValueError("Version 1 signers must be sorted and unique")
        return OffchainMessage("v1", _check_text(data[position:]), signers=keys)
    if layout == "cli":
        message_format = OffchainMessageFormat(_take(data, position, 1)[0])
        text = _decode_v0_text(data, message_format, position + 1)
        return OffchainMessage("cli", text, message_format)
    domain = _take(data, position, _KEY_LENGTH)
    message_format = OffchainMessageFormat(_take(data, position + _KEY_LENGTH, 1)[0])
    keys, position = _split_keys(data, position + _KEY_LENGTH + 1)
    text = _decode_v0_text(data, message_format, position)
    return OffchainMessage("v0", text, message_format, keys, domain)


def decode_offchain_message(
    data: bytes, *, layout: OffchainLayout | None = None
) -> OffchainMessage:
    """Read the bytes of an off-chain message and validate them.

    Args:
        data: Bytes produced by :func:`encode_offchain_message`, the Solana CLI or
            another SDK.
        layout: The expected layout. By default it is detected.

    Returns:
        The decoded :class:`OffchainMessage`.

    Raises:
        ValueError: If the bytes are not a valid off-chain message, or if both
            version 0 layouts could explain them (then pass ``layout``).

    Example:
        >>> data = b"\\xffsolana offchain\\x00\\x00\\x0c\\x00Test Message"
        >>> decoded = decode_offchain_message(data)
        >>> decoded.layout, decoded.message
        ('cli', 'Test Message')
    """
    raw = bytes(data)
    if layout is not None and layout not in _LAYOUTS:
        raise ValueError(f"layout must be one of {_LAYOUTS}")
    if not raw.startswith(SIGNING_DOMAIN):
        raise ValueError("Data does not start with the off-chain signing domain")
    version = _take(raw, len(SIGNING_DOMAIN), 1)[0]
    if version > 1:
        raise ValueError(f"Unsupported off-chain message version: {version}")
    if layout is not None:
        if (layout == "v1") != (version == 1):
            raise ValueError(f'Version {version} data does not use layout "{layout}"')
        return _decode_layout(raw, layout)
    if version == 1:
        return _decode_layout(raw, "v1")

    found: list[OffchainMessage] = []
    failure: ValueError | None = None
    for candidate in ("cli", "v0"):
        try:
            found.append(_decode_layout(raw, candidate))
        except ValueError as error:
            failure = error
    if len(found) == 2:
        raise ValueError('Ambiguous version 0 data; pass layout="cli" or layout="v0"')
    if not found:
        raise ValueError("Invalid version 0 off-chain message") from failure
    return found[0]


def sign_offchain_message(
    keypair: Keypair,
    message: str | bytes,
    *,
    layout: OffchainLayout = "cli",
    signers: Sequence[PublicKeyLike] | None = None,
    application_domain: PublicKeyLike | None = None,
    message_format: OffchainMessageFormat | int | None = None,
) -> Signature:
    """Sign an off-chain message.

    With the default layout the signature equals the output of
    ``solana sign-offchain-message`` and passes
    ``solana verify-offchain-signature``.

    Args:
        keypair: The signer.
        message: The text to sign.
        layout: Byte layout, see :func:`encode_offchain_message`.
        signers: All accounts that must sign, for ``"v0"`` and ``"v1"``. Defaults
            to ``keypair`` alone, and must include it.
        application_domain: See :func:`encode_offchain_message`.
        message_format: See :func:`encode_offchain_message`.

    Returns:
        The signature. ``str(signature)`` is its base58 text.

    Raises:
        ValueError: If the message cannot be encoded or ``signers`` leaves out
            ``keypair``.

    Example:
        >>> keypair = Keypair.from_seed(bytes([7] * 32))
        >>> signature = sign_offchain_message(keypair, "hello")
        >>> verify_offchain_message(keypair.public_key, "hello", signature)
        True
    """
    if signers is None:
        signers = () if layout == "cli" else (keypair.public_key,)
    elif layout != "cli" and keypair.public_key not in map(_public_key, signers):
        raise ValueError("signers must include the signing keypair")
    data = encode_offchain_message(
        message,
        layout=layout,
        signers=signers,
        application_domain=application_domain,
        message_format=message_format,
    )
    return keypair.sign_message(data)


def verify_offchain_message(
    public_key: PublicKeyLike,
    message: str | bytes,
    signature: SignatureLike,
    *,
    layout: OffchainLayout = "cli",
    signers: Sequence[PublicKeyLike] | None = None,
    application_domain: PublicKeyLike | None = None,
    message_format: OffchainMessageFormat | int | None = None,
) -> bool:
    """Check one signature over an off-chain message.

    Args:
        public_key: The account that should have signed.
        message: The original text, not the encoded bytes.
        signature: Signature as bytes, base58 or base64 text.
        layout: Layout the signer used, see :func:`encode_offchain_message`.
        signers: All required signers, for ``"v0"`` and ``"v1"``. Defaults to
            ``public_key`` alone. With several signers, call this once for each.
        application_domain: See :func:`encode_offchain_message`.
        message_format: See :func:`encode_offchain_message`.

    Returns:
        ``True`` only if the signature is valid. A malformed signature, or a text
        that cannot be encoded in this layout, gives ``False``.

    Raises:
        ValueError: If ``layout`` is unknown, a public key is invalid, or
            ``signers`` leaves out ``public_key``.

    Example:
        Accept a signature made with ``solana sign-offchain-message "hello"``::

            verify_offchain_message(address, "hello", signature_from_cli)
    """
    key = _public_key(public_key)
    if layout not in _LAYOUTS:
        raise ValueError(f"layout must be one of {_LAYOUTS}")
    if signers is None:
        signers = () if layout == "cli" else (key,)
    signers = [_public_key(signer) for signer in signers]
    if layout != "cli" and key not in signers:
        raise ValueError("signers must include public_key")
    try:
        data = encode_offchain_message(
            message,
            layout=layout,
            signers=signers,
            application_domain=application_domain,
            message_format=message_format,
        )
    except ValueError:
        return False
    return verify_wallet_signature(key, data, signature)


# ============================================================================
# Plain wallet messages
# ============================================================================


def _signature_candidates(signature: SignatureLike) -> list[bytes]:
    if isinstance(signature, Signature):
        return [bytes(signature)]
    if isinstance(signature, (bytes, bytearray, memoryview)):
        return [bytes(signature)]
    if not isinstance(signature, str):
        raise TypeError("signature must be bytes, str or Signature")
    text = signature.strip()
    # 64 bytes take at most 88 characters in base58 and in base64.
    if len(text) > 88:
        return []
    found = []
    try:
        found.append(b58decode(text))
    except ValueError:
        pass
    try:
        padded = text + "=" * (-len(text) % 4)
        found.append(base64.b64decode(padded, validate=True))
    except (binascii.Error, ValueError):
        pass
    return found


def verify_wallet_signature(
    public_key: PublicKeyLike, message: str | bytes, signature: SignatureLike
) -> bool:
    """Check a signature made by a wallet's ``signMessage``.

    Wallets sign the raw message bytes with Ed25519 and add no prefix.

    This proves only that the key signed this text at some time. For a login, put
    a fresh random nonce in the text and accept it once, or use
    :func:`verify_sign_in`.

    Args:
        public_key: The wallet address.
        message: The exact text or bytes shown to the user.
        signature: 64 signature bytes, or their base58 or base64 text.

    Returns:
        ``True`` only if the signature is valid. A malformed signature gives
        ``False``.

    Raises:
        TypeError: If ``message`` or ``signature`` has an unsupported type.
        ValueError: If ``public_key`` is not a valid address.

    Example:
        >>> wallet = Keypair.from_seed(bytes([7] * 32))
        >>> signature = str(wallet.sign_message("log in: 8f3a"))
        >>> verify_wallet_signature(wallet.public_key, "log in: 8f3a", signature)
        True
        >>> verify_wallet_signature(wallet.public_key, "another text", signature)
        False
    """
    key = _public_key(public_key)
    data = _message_bytes(message)
    for candidate in _signature_candidates(signature):
        if len(candidate) != _SIGNATURE_LENGTH:
            continue
        try:
            VerifyKey(key._bytes).verify(data, candidate)
            return True
        except (BadSignatureError, ValueError):
            continue
    return False


# ============================================================================
# Sign-In With Solana
# ============================================================================

_SIGN_IN_SUFFIX = " wants you to sign in with your Solana account:"
_LINE_BREAKS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_SIGN_IN_FIELDS = (
    ("uri", "URI", "uri"),
    ("version", "Version", "version"),
    ("chain_id", "Chain ID", "chainId"),
    ("nonce", "Nonce", "nonce"),
    ("issued_at", "Issued At", "issuedAt"),
    ("expiration_time", "Expiration Time", "expirationTime"),
    ("not_before", "Not Before", "notBefore"),
    ("request_id", "Request ID", "requestId"),
)


def _check_no_line_breaks(name: str, value: str) -> None:
    if any(ch in _LINE_BREAKS for ch in value):
        raise ValueError(f"{name} cannot contain a line break")


@dataclass(frozen=True, slots=True)
class SignInInput:
    """The fields of a Sign-In With Solana request.

    Only ``domain`` is required here. Fields left as ``None`` do not appear in the
    message.

    Attributes:
        domain: Host that asks for the login, such as ``"example.com"``.
        address: Wallet address. Leave ``None`` when the server does not know it
            yet, and the wallet fills it in.
        statement: One line of text for the user.
        uri: URL of the login page.
        version: Message version. The specification allows only ``"1"``.
        chain_id: ``"mainnet"``, ``"devnet"``, ``"testnet"``, ``"localnet"`` or the
            same with a ``"solana:"`` prefix.
        nonce: At least 8 random letters and digits, used once.
        issued_at: ISO 8601 time with a time zone, such as
            ``"2026-01-01T00:00:00Z"``.
        expiration_time: ISO 8601 time after which the login is refused.
        not_before: ISO 8601 time before which the login is refused.
        request_id: Your own identifier for the request.
        resources: URIs to list in the message.

    Example:
        >>> SignInInput(domain="example.com", nonce="8f3a91bc").to_dict()
        {'domain': 'example.com', 'nonce': '8f3a91bc'}
    """

    domain: str
    address: str | None = None
    statement: str | None = None
    uri: str | None = None
    version: str | None = None
    chain_id: str | None = None
    nonce: str | None = None
    issued_at: str | None = None
    expiration_time: str | None = None
    not_before: str | None = None
    request_id: str | None = None
    resources: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.address, PublicKey):
            object.__setattr__(self, "address", str(self.address))
        if self.resources is not None:
            if isinstance(self.resources, str):
                raise TypeError("resources must be a sequence of strings")
            object.__setattr__(self, "resources", tuple(self.resources))
        for item in fields(self):
            value = getattr(self, item.name)
            values = value if isinstance(value, tuple) else (value,)
            if not all(isinstance(v, str) or v is None for v in values):
                raise TypeError(f"{item.name} must be text")
        if self.statement == "":
            object.__setattr__(self, "statement", None)
        if not isinstance(self.domain, str) or not self.domain:
            raise ValueError("domain is required")
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name == "resources":
                if value is not None:
                    for entry in value:
                        if not entry:
                            raise ValueError("resources entries cannot be empty")
                        _check_no_line_breaks("resources", entry)
                continue
            if value is not None:
                if item.name != "domain" and value == "":
                    raise ValueError(
                        f"{item.name} cannot be empty; pass None to omit it"
                    )
                _check_no_line_breaks(item.name, value)
        if (
            self.statement is not None
            and _parse_sign_in_fields([self.statement]) is not None
        ):
            raise ValueError("statement cannot look like a Sign-In With Solana field")

    def to_dict(self) -> dict[str, Any]:
        """Return the object to pass to the wallet's ``signIn``.

        Returns:
            A JSON-serializable dict with the wallet standard's camelCase names,
            without the fields that are ``None``.

        Example:
            >>> SignInInput(domain="example.com", chain_id="mainnet").to_dict()
            {'domain': 'example.com', 'chainId': 'mainnet'}
        """
        names = {name: camel for name, _, camel in _SIGN_IN_FIELDS}
        result: dict[str, Any] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            if value is not None:
                result[names.get(item.name, item.name)] = (
                    list(value) if isinstance(value, tuple) else value
                )
        return result


SignInFailure = Literal[
    "invalid_signature",
    "malformed_message",
    "address_mismatch",
    "domain_mismatch",
    "field_mismatch",
    "invalid_time",
    "expired",
    "not_yet_valid",
]
"""Why a sign-in was refused. See :class:`SignInResult`."""


@dataclass(frozen=True, slots=True)
class SignInResult:
    """Outcome of :func:`verify_sign_in`. It is truthy only on success.

    Attributes:
        ok: Whether the login may proceed.
        reason: ``None`` on success, otherwise one of:

            * ``"invalid_signature"``: not signed by this key, or malformed;
            * ``"malformed_message"``: not a Sign-In With Solana message;
            * ``"address_mismatch"``: the message names another wallet;
            * ``"domain_mismatch"``: the message was made for another site;
            * ``"field_mismatch"``: another field, such as the nonce, differs;
            * ``"invalid_time"``: a time in the message cannot be read;
            * ``"expired"`` or ``"not_yet_valid"``: outside the time limits.
        detail: One sentence for logs. It can quote text from the message.
        sign_in: The parsed message. ``None`` if the signature is invalid or the
            message is malformed. Trust it only when ``ok`` is true.

    Example:
        >>> bool(SignInResult(False, "expired", "The sign-in expired"))
        False
    """

    ok: bool
    reason: SignInFailure | None = None
    detail: str = ""
    sign_in: SignInInput | None = None

    def __bool__(self) -> bool:
        return self.ok


def create_sign_in_message(sign_in: SignInInput) -> str:
    """Build the text a wallet shows and signs for a sign-in request.

    The text is byte-identical to ``createSignInMessageText`` of
    ``@solana/wallet-standard-util``. Wallets normally build it themselves, so a
    backend needs this only for tests or for wallets without ``signIn``.

    Args:
        sign_in: The request. ``address`` must be set.

    Returns:
        The message text. Empty fields are left out, as in the reference.

    Raises:
        ValueError: If ``address`` is missing, or a field contains a line break,
            which could imitate another field.

    Example:
        >>> print(create_sign_in_message(SignInInput(
        ...     domain="example.com",
        ...     address="9B5XszUGdMaxCZ7uSQhPzdks5ZQSmWxrmzCSvtJ6Ns6g",
        ...     nonce="8f3a91bc",
        ... )))
        example.com wants you to sign in with your Solana account:
        9B5XszUGdMaxCZ7uSQhPzdks5ZQSmWxrmzCSvtJ6Ns6g
        <BLANKLINE>
        Nonce: 8f3a91bc
    """
    if not sign_in.address:
        raise ValueError("address is required to create a sign-in message")
    for item in fields(sign_in):
        value = getattr(sign_in, item.name)
        for text in value if isinstance(value, tuple) else (value,):
            if text is not None:
                _check_no_line_breaks(item.name, text)
    blocks = [f"{sign_in.domain}{_SIGN_IN_SUFFIX}\n{sign_in.address}"]
    if sign_in.statement:
        blocks.append(sign_in.statement)
    lines = [
        f"{label}: {getattr(sign_in, name)}"
        for name, label, _ in _SIGN_IN_FIELDS
        if getattr(sign_in, name)
    ]
    if sign_in.resources is not None:
        lines.append("Resources:")
        lines += [f"- {resource}" for resource in sign_in.resources]
    if lines:
        blocks.append("\n".join(lines))
    text = "\n\n".join(blocks)
    if parse_sign_in_message(text) != sign_in:
        raise ValueError(
            "Sign-In With Solana input cannot be represented unambiguously"
        )
    return text


def _parse_sign_in_fields(lines: list[str]) -> dict[str, Any] | None:
    """Parse a whole block of ``Label: value`` lines, or return ``None``."""
    found: dict[str, Any] = {}
    position = 0
    for name, label, _ in _SIGN_IN_FIELDS:
        prefix = f"{label}: "
        if position < len(lines) and lines[position].startswith(prefix):
            value = lines[position][len(prefix) :]
            if not value:
                return None
            found[name] = value
            position += 1
    if position < len(lines) and lines[position] == "Resources:":
        resources = lines[position + 1 :]
        if any(len(line) < 3 or not line.startswith("- ") for line in resources):
            return None
        found["resources"] = tuple(line[2:] for line in resources)
        return found
    return found if found and position == len(lines) else None


def parse_sign_in_message(text: str | bytes) -> SignInInput:
    """Parse the text of a Sign-In With Solana message.

    Parsing proves nothing. Use :func:`verify_sign_in` to accept a login.

    It is stricter than the JavaScript reference: a statement must be a single
    line, as the specification says, and trailing line breaks are refused. So
    ``create_sign_in_message(parse_sign_in_message(text)) == text`` always holds.

    Args:
        text: Message text, or its UTF-8 bytes.

    Returns:
        The fields, with ``None`` for those that are absent.

    Raises:
        ValueError: If the text is not a well-formed sign-in message.

    Example:
        >>> parse_sign_in_message(
        ...     "example.com wants you to sign in with your Solana account:\\n"
        ...     "9B5XszUGdMaxCZ7uSQhPzdks5ZQSmWxrmzCSvtJ6Ns6g\\n\\nNonce: 8f3a91bc"
        ... ).nonce
        '8f3a91bc'
    """
    if not isinstance(text, str):
        text = _message_bytes(text).decode("utf-8")
    if any(ch in _LINE_BREAKS and ch != "\n" for ch in text):
        raise ValueError(
            "Malformed Sign-In With Solana message: unsupported line break"
        )
    head, *rest = text.split("\n")
    domain = head.removesuffix(_SIGN_IN_SUFFIX)
    if domain == head or not domain or not rest or not rest[0]:
        raise ValueError("Text is not a Sign-In With Solana message")
    address, *body = rest
    if not body:
        return SignInInput(domain, address)
    if len(body) < 2 or body[0] or not body[1]:
        raise ValueError("Malformed Sign-In With Solana message")
    # As in the reference, text that reads as fields is never a statement.
    found = _parse_sign_in_fields(body[1:])
    if found is None:
        statement = body[1]
        found = {}
        if len(body) > 2:
            found = _parse_sign_in_fields(body[3:]) if not body[2] else None
        if found is None:
            raise ValueError("Malformed Sign-In With Solana message")
        found["statement"] = statement
    return SignInInput(domain, address, **found)


def _parse_time(name: str, value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{name} has no time zone")
    return parsed


def verify_sign_in(
    expected: SignInInput,
    message: str | bytes,
    signature: SignatureLike,
    public_key: PublicKeyLike,
    *,
    now: datetime | None = None,
) -> SignInResult:
    """Check the answer of a wallet's ``signIn`` against the request you sent.

    The signature must be valid, the message must name ``public_key`` as its
    address, and every field must equal the one in ``expected``, including fields
    that are absent. This matches ``verifySignIn`` of
    ``@solana/wallet-standard-util``, which does not check times; this function
    also enforces ``expiration_time`` and ``not_before``.

    Two duties stay with the caller. Load ``expected`` from your own storage, never
    from the browser. And delete it once used, because a repeated message verifies
    again until it expires.

    Args:
        expected: The request the server created. ``address`` may be ``None`` to
            accept any wallet; read the wallet from ``result.sign_in.address``.
        message: The signed message returned by the wallet (``signedMessage``).
        signature: Signature as bytes, base58 or base64 text.
        public_key: The account returned by the wallet.
        now: Current time with a time zone, for tests. Defaults to the clock.

    Returns:
        A :class:`SignInResult`. Bad data from the wallet never raises.

    Raises:
        ValueError: If ``now`` has no time zone.
        TypeError: If ``message`` or ``signature`` has an unsupported type.

    Example:
        >>> wallet = Keypair.from_seed(bytes([7] * 32))
        >>> request = SignInInput(domain="example.com", nonce="8f3a91bc")
        >>> text = create_sign_in_message(SignInInput(
        ...     domain="example.com", address=str(wallet.public_key), nonce="8f3a91bc"
        ... ))
        >>> signature = wallet.sign_message(text)
        >>> verify_sign_in(request, text, signature, wallet.public_key).ok
        True
        >>> other = SignInInput(domain="example.com", nonce="another1")
        >>> verify_sign_in(other, text, signature, wallet.public_key).detail
        "nonce is '8f3a91bc', expected 'another1'"
    """
    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        raise ValueError("now must have a time zone")

    try:
        data = _message_bytes(message)
        key = _public_key(public_key)
        valid = verify_wallet_signature(key, data, signature)
    except ValueError:
        valid = False
    if not valid:
        return SignInResult(
            False, "invalid_signature", "The signature does not match the public key"
        )
    try:
        signed = parse_sign_in_message(data)
    except ValueError as error:
        return SignInResult(False, "malformed_message", str(error))

    def refuse(reason: SignInFailure, detail: str) -> SignInResult:
        return SignInResult(False, reason, detail, signed)

    if signed.address != str(key):
        return refuse(
            "address_mismatch", f"The message is for {signed.address!r}, not {key}"
        )
    for item in fields(expected):
        name = item.name
        wanted, got = getattr(expected, name), getattr(signed, name)
        if name == "address" and wanted is None:
            continue
        if wanted != got:
            reason: SignInFailure = "field_mismatch"
            if name in ("address", "domain"):
                reason = "address_mismatch" if name == "address" else "domain_mismatch"
            return refuse(reason, f"{name} is {got!r}, expected {wanted!r}")

    try:
        times = {
            name: _parse_time(name, value)
            for name in ("issued_at", "expiration_time", "not_before")
            if (value := getattr(signed, name)) is not None
        }
    except ValueError as error:
        return refuse("invalid_time", f"The message has an invalid time: {error}")
    if "expiration_time" in times and now >= times["expiration_time"]:
        return refuse("expired", f"The sign-in expired at {signed.expiration_time}")
    if "not_before" in times and now < times["not_before"]:
        return refuse(
            "not_yet_valid", f"The sign-in is not valid before {signed.not_before}"
        )
    return SignInResult(True, sign_in=signed)


__all__ = [
    "SIGNING_DOMAIN",
    "OffchainLayout",
    "OffchainMessage",
    "OffchainMessageFormat",
    "SignInFailure",
    "SignInInput",
    "SignInResult",
    "create_sign_in_message",
    "decode_offchain_message",
    "encode_offchain_message",
    "parse_sign_in_message",
    "sign_offchain_message",
    "verify_offchain_message",
    "verify_sign_in",
    "verify_wallet_signature",
]
