"""x402 ("HTTP 402 Payment Required") payments on Solana in pure Python.

Pay for an API that answers ``402 Payment Required``::

    import httpx
    from solathon import Client, Keypair
    from solathon.x402 import decode_payment_response, pay_and_fetch

    payer = Keypair.from_file("~/.config/solana/id.json")
    with Client("https://api.devnet.solana.com") as client, httpx.Client() as http:
        response = pay_and_fetch(
            http, "GET", "https://api.example.com/weather",
            client=client, payer=payer,
            max_amount=10_000,  # base units: at most 0.01 USDC
        )
        print(response.json(), decode_payment_response(response).transaction)

Implements the ``exact`` scheme of x402 v2 (``PAYMENT-*`` headers) and v1
(``X-PAYMENT`` header) for SPL Token and Token-2022 mints. The payer signs one
``TransferChecked``; the facilitator's ``feePayer`` pays the SOL network fee and
submits the transaction, so the payer needs the token but no SOL.

Everything that is ambiguous is refused with :class:`X402Error` *before* a
signature exists: other schemes or chains, an RPC client on another cluster, an
amount above ``max_amount``, ``extra.splits``, ``extra.ataCreationRequired`` and
``extra`` fields this module does not know.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from .async_client import AsyncClient
from .client import Client
from .core.compute_budget import (
    COMPUTE_BUDGET_PROGRAM_ID,
    set_compute_unit_limit,
    set_compute_unit_price,
)
from .core.instructions import MEMO_PROGRAM_ID, Instruction, create_memo
from .core.types.block import BlockHash
from .keypair import Keypair
from .publickey import PublicKey, PublicKeyLike
from .signature import Signature
from .token import (
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_IDS,
    TokenMint,
    ensure_transfer_extensions_supported,
    get_associated_token_address,
    transfer_checked,
)
from .transaction import DEFAULT_SIGNATURE
from .utils import RPCRequestError, unwrap_rpc_response
from .versioned import (
    MessageV0,
    MessageV1,
    TransactionConfig,
    VersionedMessage,
    VersionedTransaction,
)

SOLANA_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
"""CAIP-2 id of Solana mainnet-beta."""
SOLANA_DEVNET = "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1"
"""CAIP-2 id of Solana devnet."""
SOLANA_TESTNET = "solana:4uhcVJyU9pJkvQyS88uRDiswHXSCkY3z"
"""CAIP-2 id of Solana testnet."""

USDC_MAINNET = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
"""Circle's USDC mint on mainnet (6 decimals)."""
USDC_DEVNET = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
"""Circle's USDC mint on devnet (6 decimals)."""

_USDC_BY_NETWORK = {SOLANA_MAINNET: USDC_MAINNET, SOLANA_DEVNET: USDC_DEVNET}
_V1_NETWORKS = {
    "solana": SOLANA_MAINNET,
    "solana-devnet": SOLANA_DEVNET,
    "solana-testnet": SOLANA_TESTNET,
}

_REQUIRED_HEADER = "PAYMENT-REQUIRED"
_PAYMENT_HEADERS = {2: "PAYMENT-SIGNATURE", 1: "X-PAYMENT"}
_RESPONSE_HEADERS = ("PAYMENT-RESPONSE", "X-PAYMENT-RESPONSE")

_LIGHTHOUSE_PROGRAM_ID = PublicKey("L2TExMFKdjpN9kozasaurPirfHy9P8sbXoAN1qA3S95")
_U64_MAX = 2**64 - 1
_MAX_MEMO_BYTES = 256
_MAX_HEADER_BYTES = 64 * 1024
_MAX_BODY_BYTES = 256 * 1024
_COMPUTE_UNIT_PRICE = 1  # micro-lamports per compute unit
_LOADED_ACCOUNTS_DATA_SIZE_LIMIT = 4_194_304
_MAX_COMPUTE_UNITS = 400_000
_MAX_COMPUTE_UNIT_PRICE = 5_000_000  # micro-lamports: 5 lamports per compute unit

_CANONICAL_AMOUNT = re.compile(r"0|[1-9][0-9]*")
_SOLANA_CAIP2 = re.compile(r"solana:[1-9A-HJ-NP-Za-km-z]{32}")

# ``extra`` keys that define the payment. All are validated in ``_payment_terms``.
_TERM_KEYS = frozenset(
    {
        "assetTransferMethod",
        "ataCreationRequired",
        "decimals",
        "feePayer",
        "memo",
        "paymentFlow",
        "recentBlockhash",
        "splits",
        "transactionVersions",
    }
)
# ``extra`` keys that only describe the asset or the facilitator.
_INFORMATIONAL_KEYS = frozenset(
    {
        "ataCreationSponsored",
        "features",
        "lastValidBlockHeight",
        "maxSplits",
        "name",
        "symbol",
        "version",
    }
)
_REQUIREMENT_KEYS = frozenset(
    {"scheme", "network", "asset", "payTo", "maxTimeoutSeconds", "extra"}
)


class X402Error(ValueError):
    """An x402 message or payment that was refused.

    Attributes:
        reason: Stable machine-readable code. The spec's code where one exists
            (for example ``"invalid_exact_svm_payload_mint_mismatch"``).

    Example::

        try:
            payment = create_payment(client, payer, requirements, max_amount=10_000)
        except X402Error as error:
            print(error.reason, error)  # nothing was signed
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


# ============================================================================
# Data types
# ============================================================================


@dataclass(frozen=True, slots=True)
class PaymentRequirements:
    """One way to pay, as offered in a 402 response's ``accepts`` list.

    Usually obtained from :func:`parse_payment_required` and
    :func:`select_requirements`; servers get one from
    :func:`build_payment_required`.

    Args:
        scheme: Payment scheme. Only ``"exact"`` can be paid.
        network: CAIP-2 id (v2) such as :data:`SOLANA_MAINNET`, or a v1 name
            such as ``"solana-devnet"``.
        amount: Price in base units of ``asset`` (``10_000`` = 0.01 USDC).
        asset: Token mint address.
        pay_to: Recipient wallet address (not its token account).
        max_timeout_seconds: Time the server allows for the payment.
        extra: Scheme data. Solana needs ``extra["feePayer"]``.
        x402_version: Protocol version of the 402 response, 1 or 2.
        resource: ``resource`` object of the 402 response, echoed when paying.
        extensions: ``extensions`` object of the 402 response, echoed likewise.
        other: Remaining wire fields, kept so the offer is echoed unchanged.

    Example::

        offer = select_requirements(parse_payment_required(response))
        print(offer.amount, offer.asset, offer.pay_to)
    """

    scheme: str
    network: str
    amount: int
    asset: str
    pay_to: str
    max_timeout_seconds: int = 60
    extra: dict[str, Any] | None = None
    x402_version: int = 2
    resource: dict[str, Any] | None = None
    extensions: dict[str, Any] | None = None
    other: dict[str, Any] = field(default_factory=dict)

    @property
    def caip2_network(self) -> str:
        """CAIP-2 id of :attr:`network`, translating v1 names.

        Raises:
            X402Error: If the network is not a Solana cluster.

        Example::

            offer.caip2_network == SOLANA_DEVNET
        """
        return _caip2(self.network, self.x402_version)

    def to_dict(self) -> dict[str, Any]:
        """Return the wire JSON object, equal to the one that was parsed.

        Example::

            requests_body = {"paymentRequirements": offer.to_dict()}
        """
        amount_key = "amount" if self.x402_version == 2 else "maxAmountRequired"
        result: dict[str, Any] = {
            **self.other,
            "scheme": self.scheme,
            "network": self.network,
            amount_key: str(self.amount),
            "asset": self.asset,
            "payTo": self.pay_to,
            "maxTimeoutSeconds": self.max_timeout_seconds,
        }
        if self.extra is not None:
            result["extra"] = self.extra
        return result


@dataclass(frozen=True, slots=True)
class PaymentRequired:
    """A parsed (or built) 402 response.

    Args:
        x402_version: Protocol version, 1 or 2.
        accepts: The Solana offers, in server order.
        resource: Description of the paid resource (v2), if given.
        error: Human-readable reason, if given. Untrusted server text.
        extensions: Protocol extensions (v2), if given.
        other_networks: Networks of offers on other chains, which are skipped.

    Example::

        required = parse_payment_required(response)
        for offer in required.accepts:
            print(offer.network, offer.asset, offer.amount)
    """

    x402_version: int
    accepts: tuple[PaymentRequirements, ...]
    resource: dict[str, Any] | None = None
    error: str | None = None
    extensions: dict[str, Any] | None = None
    other_networks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return the wire JSON object.

        Example::

            required.to_dict()["accepts"][0]["payTo"]
        """
        result: dict[str, Any] = {"x402Version": self.x402_version}
        if self.error is not None:
            result["error"] = self.error
        if self.resource is not None:
            result["resource"] = self.resource
        result["accepts"] = [offer.to_dict() for offer in self.accepts]
        if self.extensions is not None:
            result["extensions"] = self.extensions
        return result

    @property
    def headers(self) -> dict[str, str]:
        """Headers to send with status 402 (empty for v1, which uses the body).

        Example::

            return JSONResponse(required.body, 402, headers=required.headers)
        """
        if self.x402_version == 1:
            return {}
        return {_REQUIRED_HEADER: _encode_header(self.to_dict())}

    @property
    def body(self) -> dict[str, Any]:
        """JSON body to send with status 402 (empty object for v2).

        Example::

            json.dumps(required.body)
        """
        return self.to_dict() if self.x402_version == 1 else {}


@dataclass(frozen=True, slots=True)
class PaymentPayload:
    """A signed payment, ready to be sent as a request header.

    Args:
        x402_version: Protocol version, 1 or 2.
        scheme: Payment scheme (``"exact"``).
        network: Network id exactly as the server wrote it.
        transaction: Base64 transaction signed by the payer only.
        accepted: The offer being paid (v2; ``None`` when a v1 header is parsed).
        resource: Echo of the 402 response's ``resource``.
        extensions: Echo of the 402 response's ``extensions``.

    Example::

        payment = create_payment(client, payer, offer, max_amount=10_000)
        httpx.get(url, headers={payment.header_name: payment.header_value})
    """

    x402_version: int
    scheme: str
    network: str
    transaction: str
    accepted: PaymentRequirements | None = None
    resource: dict[str, Any] | None = None
    extensions: dict[str, Any] | None = None

    @property
    def header_name(self) -> str:
        """``"PAYMENT-SIGNATURE"`` for v2, ``"X-PAYMENT"`` for v1.

        Example::

            headers[payment.header_name] = payment.header_value
        """
        return _PAYMENT_HEADERS[self.x402_version]

    @property
    def header_value(self) -> str:
        """Base64 JSON to send in the :attr:`header_name` header.

        Example::

            headers[payment.header_name] = payment.header_value
        """
        return _encode_header(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """Return the wire JSON object (what a facilitator receives).

        Example::

            payment.to_dict()["payload"]["transaction"]
        """
        inner = {"transaction": self.transaction}
        if self.x402_version == 1:
            return {
                "x402Version": 1,
                "scheme": self.scheme,
                "network": self.network,
                "payload": inner,
            }
        if self.accepted is None:
            raise X402Error("invalid_payload", "A v2 payment needs `accepted`")
        result: dict[str, Any] = {"x402Version": 2}
        if self.resource is not None:
            result["resource"] = self.resource
        result["accepted"] = self.accepted.to_dict()
        result["payload"] = inner
        if self.extensions is not None:
            result["extensions"] = self.extensions
        return result

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> PaymentPayload:
        """Parse the payment header of an incoming request (server side).

        Args:
            headers: Request headers; names are matched case-insensitively.

        Returns:
            The parsed payment. It is *not* verified yet.

        Raises:
            X402Error: If no payment header, or more than one, is present, or
                if it is malformed.

        Example::

            payment = PaymentPayload.from_headers(request.headers)
            verify_payment_transaction(payment, requirements)
        """
        found = [
            (version, value)
            for version, name in _PAYMENT_HEADERS.items()
            if (value := _header(headers, name)) is not None
        ]
        if len(found) != 1:
            raise X402Error(
                "invalid_payload",
                "Expected exactly one PAYMENT-SIGNATURE or X-PAYMENT header",
            )
        version, value = found[0]
        name = _PAYMENT_HEADERS[version]
        data = _decode_header(value, name)
        _check_version(data, version, name)
        transaction = _get(_get(data, "payload", dict, name), "transaction", str, name)
        if version == 1:
            return cls(
                x402_version=1,
                scheme=_get(data, "scheme", str, name),
                network=_get(data, "network", str, name),
                transaction=transaction,
            )
        resource = _get(data, "resource", dict, name, optional=True)
        extensions = _get(data, "extensions", dict, name, optional=True)
        accepted = _parse_requirements(
            _get(data, "accepted", dict, name), 2, resource, extensions
        )
        return cls(
            x402_version=2,
            scheme=accepted.scheme,
            network=accepted.network,
            transaction=transaction,
            accepted=accepted,
            resource=resource,
            extensions=extensions,
        )


@dataclass(frozen=True, slots=True)
class SettlementResponse:
    """The outcome of a payment, as claimed by the server or facilitator.

    This is a statement, not a proof. To be certain, look up
    :attr:`transaction` with ``client.get_transaction``.

    Args:
        success: Whether the payment settled.
        transaction: Transaction signature, or ``""`` if none was broadcast.
        network: Network id.
        payer: Payer wallet address, if given.
        error_reason: Machine-readable failure code, if given. With
            ``"settlement_pending"`` the payment may still land: check
            :attr:`transaction` on chain before paying again.
        error_message: Human-readable failure text, if given.
        amount: Settled amount in base units, if given.
        extensions: Protocol extensions, if given.

    Example::

        settlement = decode_payment_response(response)
        if not settlement.success:
            print(settlement.error_reason)
    """

    success: bool
    transaction: str
    network: str
    payer: str | None = None
    error_reason: str | None = None
    error_message: str | None = None
    amount: int | None = None
    extensions: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the wire JSON object.

        Example::

            settlement.to_dict()["transaction"]
        """
        optional = {
            "payer": self.payer,
            "errorReason": self.error_reason,
            "errorMessage": self.error_message,
            "amount": None if self.amount is None else str(self.amount),
            "extensions": self.extensions,
        }
        return {
            "success": self.success,
            "transaction": self.transaction,
            "network": self.network,
            **{key: value for key, value in optional.items() if value is not None},
        }

    @property
    def header_value(self) -> str:
        """Value for the ``PAYMENT-RESPONSE`` (v1: ``X-PAYMENT-RESPONSE``) header.

        Example::

            response.headers["PAYMENT-RESPONSE"] = settlement.header_value
        """
        return _encode_header(self.to_dict())


@dataclass(frozen=True, slots=True)
class VerifyResponse:
    """A facilitator's answer to ``/verify``.

    Args:
        is_valid: Whether the facilitator would settle the payment.
        payer: Payer wallet address, if given.
        invalid_reason: Machine-readable code when invalid.
        invalid_message: Human-readable text when invalid.

    Example::

        if not facilitator.verify(payment, requirements).is_valid:
            ...  # answer 402 again
    """

    is_valid: bool
    payer: str | None = None
    invalid_reason: str | None = None
    invalid_message: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedPayment:
    """What a payment transaction does, per :func:`verify_payment_transaction`.

    Args:
        payer: Wallet that authorizes the transfer.
        source: Token account debited.
        destination: Recipient's associated token account.
        amount: Amount in base units.
        token_program_id: SPL Token or Token-2022.
        transaction: The decoded transaction, lacking the fee payer signature.

    Example::

        verified = verify_payment_transaction(payment, requirements)
        verified.transaction.signers = [fee_payer_keypair]
        verified.transaction.sign()
    """

    payer: PublicKey
    source: PublicKey
    destination: PublicKey
    amount: int
    token_program_id: PublicKey
    transaction: VersionedTransaction


# ============================================================================
# Client side: parse and select
# ============================================================================


def parse_payment_required(
    response: httpx.Response | Mapping[str, str],
    body: bytes | str | Mapping[str, Any] | None = None,
) -> PaymentRequired:
    """Parse a 402 response (v2 ``PAYMENT-REQUIRED`` header or v1 JSON body).

    The v2 header wins when both are present. Offers on other chains are
    skipped and listed in ``other_networks``.

    Args:
        response: An ``httpx.Response`` with status 402, or its headers.
        body: Response body; only used when ``response`` is a headers mapping.

    Returns:
        The parsed response.

    Raises:
        X402Error: If this is not an x402 response or it is malformed.

    Example::

        response = httpx.get(url)
        if response.status_code == 402:
            required = parse_payment_required(response)
    """
    if isinstance(response, httpx.Response):
        if body is not None:
            raise TypeError("body is only for a headers mapping")
        if response.status_code != 402:
            raise X402Error(
                "invalid_payment_required",
                f"Expected HTTP status 402, got {response.status_code}",
            )
        headers: Mapping[str, str] = response.headers
        body = response.content
    else:
        headers = response

    header = _header(headers, _REQUIRED_HEADER)
    if header is not None:
        version, where = 2, _REQUIRED_HEADER
        data = _decode_header(header, where)
    else:
        version, where = 1, "402 response body"
        if not body:
            raise X402Error(
                "invalid_payment_required",
                "Not an x402 response: no PAYMENT-REQUIRED header and no body",
            )
        data = dict(body) if isinstance(body, Mapping) else _load_json(body, where)
    _check_version(data, version, where)

    resource = extensions = None
    if version == 2:
        resource = _get(data, "resource", dict, where, optional=True)
        extensions = _get(data, "extensions", dict, where, optional=True)
    accepts: list[PaymentRequirements] = []
    other_networks: list[str] = []
    for entry in _get(data, "accepts", list, where):
        if not isinstance(entry, dict):
            raise X402Error("invalid_payment_requirements", "Offer is not an object")
        network = _get(entry, "network", str, where)
        if network in _V1_NETWORKS or network.startswith("solana:"):
            accepts.append(_parse_requirements(entry, version, resource, extensions))
        else:
            other_networks.append(network)
    return PaymentRequired(
        x402_version=version,
        accepts=tuple(accepts),
        resource=resource,
        error=_get(data, "error", str, where, optional=True),
        extensions=extensions,
        other_networks=tuple(other_networks),
    )


def select_requirements(
    payment_required: PaymentRequired,
    *,
    network: str | None = None,
    asset: PublicKeyLike | None = None,
    max_amount: int | None = None,
) -> PaymentRequirements:
    """Pick the offer to pay: one this module supports, within your limits.

    Among matching offers, those settled *after* the resource is produced are
    preferred over ``upfront`` ones, then the cheapest wins.

    Args:
        payment_required: Result of :func:`parse_payment_required`.
        network: CAIP-2 id or v1 name to pay on. Required if the server offers
            several Solana clusters.
        asset: Mint to pay with. ``None`` means USDC only, because an amount
            limit says nothing about an unknown token's value.
        max_amount: Skip offers above this many base units of ``asset``.

    Returns:
        The chosen offer.

    Raises:
        X402Error: If no offer qualifies (the message says why for each), or if
            offers on several clusters qualify.

    Example::

        offer = select_requirements(
            required, network=SOLANA_DEVNET, asset=USDC_DEVNET, max_amount=10_000
        )
    """
    if max_amount is not None:
        _check_max_amount(max_amount)
    wanted = None
    if network is not None:
        wanted = _caip2(_V1_NETWORKS.get(network, network), 2)
    mint = None if asset is None else str(_as_key(asset, "asset"))

    eligible: list[PaymentRequirements] = []
    rejected = [f"{name}: not a Solana network" for name in _unique(payment_required)]
    for offer in payment_required.accepts:
        label = f"{offer.scheme} {offer.amount} of {offer.asset} on {offer.network}"
        try:
            _payment_terms(offer)
            if wanted is not None and offer.caip2_network != wanted:
                raise X402Error("invalid_network", f"network is not {wanted}")
            expected = mint or _USDC_BY_NETWORK.get(offer.caip2_network)
            if offer.asset != expected:
                raise X402Error(
                    "asset_not_allowed",
                    f"asset is not {expected or 'known; pass asset= explicitly'}",
                )
            if max_amount is not None and offer.amount > max_amount:
                raise X402Error("amount_exceeds_maximum", f"above {max_amount}")
        except X402Error as error:
            rejected.append(f"{label}: {error}")
        else:
            eligible.append(offer)
    if not eligible:
        raise X402Error(
            "no_acceptable_requirements",
            "No offer can be paid. " + ("; ".join(rejected) or "None were made."),
        )
    if len({offer.caip2_network for offer in eligible}) > 1:
        raise X402Error(
            "ambiguous_network", "Offers on several Solana clusters match; pass network"
        )
    return min(
        eligible,
        key=lambda offer: (
            (offer.extra or {}).get("paymentFlow") == "upfront",
            offer.amount,
        ),
    )


# ============================================================================
# Client side: build and pay
# ============================================================================


def create_payment(
    client: Client,
    payer: Keypair,
    requirements: PaymentRequirements,
    *,
    max_amount: int,
) -> PaymentPayload:
    """Build and sign the payment for one offer. Sends nothing to the server.

    Reads the genesis hash, the mint and a blockhash from ``client``, so the
    token program and decimals come from the chain and not from the server.
    Whoever receives the result can collect the payment for about 90 seconds.

    Args:
        client: RPC client connected to the offer's cluster.
        payer: Wallet holding the tokens. It needs no SOL.
        requirements: The offer, from :func:`select_requirements`.
        max_amount: Most you will pay, in base units of ``requirements.asset``.
            Check the asset first: this says nothing about the token's value.

    Returns:
        A payload with ``header_name`` and ``header_value``.

    Raises:
        X402Error: If the offer is refused. Nothing has been signed.
        RPCRequestError: If an RPC call fails. Nothing has been signed.

    Example::

        payment = create_payment(client, payer, offer, max_amount=10_000)
        paid = httpx.get(url, headers={payment.header_name: payment.header_value})
    """
    terms = _plan(payer, requirements, max_amount)
    _check_cluster(terms, _result(client, client.get_genesis_hash()))
    mint = _check_mint(terms, _call_mint(client, terms))
    blockhash = terms.recent_blockhash
    if blockhash is None or not _is_valid(
        client, client.is_blockhash_valid(blockhash, "confirmed")
    ):
        blockhash = _blockhash(client, client.get_latest_blockhash())
    return _sign_payment(payer, requirements, terms, mint, blockhash)


async def create_payment_async(
    client: AsyncClient,
    payer: Keypair,
    requirements: PaymentRequirements,
    *,
    max_amount: int,
) -> PaymentPayload:
    """Async version of :func:`create_payment`.

    Args:
        client: Async RPC client connected to the offer's cluster.
        payer: Wallet holding the tokens. It needs no SOL.
        requirements: The offer, from :func:`select_requirements`.
        max_amount: Most you will pay, in base units of ``requirements.asset``.

    Returns:
        A payload with ``header_name`` and ``header_value``.

    Raises:
        X402Error: If the offer is refused. Nothing has been signed.
        RPCRequestError: If an RPC call fails. Nothing has been signed.

    Example::

        payment = await create_payment_async(client, payer, offer, max_amount=10_000)
    """
    terms = _plan(payer, requirements, max_amount)
    _check_cluster(terms, _result(client, await client.get_genesis_hash()))
    try:
        account = await client.get_token_mint(terms.mint, commitment="confirmed")
    except RPCRequestError:
        raise
    except ValueError as error:
        raise _not_a_mint(terms) from error
    mint = _check_mint(terms, account)
    blockhash = terms.recent_blockhash
    if blockhash is None or not _is_valid(
        client, await client.is_blockhash_valid(blockhash, "confirmed")
    ):
        blockhash = _blockhash(client, await client.get_latest_blockhash())
    return _sign_payment(payer, requirements, terms, mint, blockhash)


def pay_and_fetch(
    http_client: httpx.Client,
    method: str,
    url: str,
    *,
    client: Client,
    payer: Keypair,
    max_amount: int,
    network: str | None = None,
    asset: PublicKeyLike | None = None,
    **request_kwargs: Any,
) -> httpx.Response:
    """Send a request and, if the answer is 402, pay once and send it again.

    At most one payment is ever made. If the paid request is answered with
    another 402, that response is returned as is. Redirects are not followed,
    and the URL must be HTTPS (or a loopback address).

    Args:
        http_client: Client used for the resource server.
        method: HTTP method.
        url: Resource URL.
        client: Solana RPC client; its cluster decides which offers qualify.
        payer: Wallet holding the tokens. It needs no SOL.
        max_amount: Most you will pay, in base units of ``asset``.
        network: Optional CAIP-2 id that ``client`` must be connected to.
        asset: Mint to pay with. ``None`` means USDC.
        **request_kwargs: Passed to httpx (``json``, ``headers``, ``params``,
            ``auth``, ``timeout`` and so on).

    Returns:
        The final response. Use :func:`decode_payment_response` for the receipt.
        If the resource was free, it is the first response.

    Raises:
        X402Error: If the 402 is not payable within your limits. Nothing was paid.
        httpx.TransportError: If a request fails. If the *paid* request failed,
            the error carries a note: check the chain before paying again.

    Example::

        response = pay_and_fetch(
            http, "POST", "https://api.example.com/search",
            client=client, payer=payer, max_amount=50_000, json={"q": "solana"},
        )
    """
    _check_max_amount(max_amount)
    send_kwargs = _send_kwargs(request_kwargs)
    request = http_client.build_request(method, url, **request_kwargs)
    _check_request(request)
    request.read()  # buffer the body so that it can be sent twice
    response = http_client.send(request, **send_kwargs)
    if response.status_code != 402:
        return response
    required = parse_payment_required(response)
    if network is None:
        network = _network_of(_result(client, client.get_genesis_hash()))
    offer = select_requirements(
        required, network=network, asset=asset, max_amount=max_amount
    )
    payment = create_payment(client, payer, offer, max_amount=max_amount)
    try:
        return http_client.send(_paid_request(request, payment), **send_kwargs)
    except httpx.HTTPError as error:
        error.add_note(_SENT_NOTE)
        raise


async def pay_and_fetch_async(
    http_client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    client: AsyncClient,
    payer: Keypair,
    max_amount: int,
    network: str | None = None,
    asset: PublicKeyLike | None = None,
    **request_kwargs: Any,
) -> httpx.Response:
    """Async version of :func:`pay_and_fetch`, with the same guarantees.

    Args:
        http_client: Async client used for the resource server.
        method: HTTP method.
        url: Resource URL.
        client: Async Solana RPC client.
        payer: Wallet holding the tokens. It needs no SOL.
        max_amount: Most you will pay, in base units of ``asset``.
        network: Optional CAIP-2 id that ``client`` must be connected to.
        asset: Mint to pay with. ``None`` means USDC.
        **request_kwargs: Passed to httpx.

    Returns:
        The final response.

    Raises:
        X402Error: If the 402 is not payable within your limits. Nothing was paid.
        httpx.TransportError: If a request fails; see :func:`pay_and_fetch`.

    Example::

        response = await pay_and_fetch_async(
            http, "GET", url, client=client, payer=payer, max_amount=10_000
        )
    """
    _check_max_amount(max_amount)
    send_kwargs = _send_kwargs(request_kwargs)
    request = http_client.build_request(method, url, **request_kwargs)
    _check_request(request)
    await request.aread()
    response = await http_client.send(request, **send_kwargs)
    if response.status_code != 402:
        return response
    required = parse_payment_required(response)
    if network is None:
        network = _network_of(_result(client, await client.get_genesis_hash()))
    offer = select_requirements(
        required, network=network, asset=asset, max_amount=max_amount
    )
    payment = await create_payment_async(client, payer, offer, max_amount=max_amount)
    try:
        return await http_client.send(_paid_request(request, payment), **send_kwargs)
    except httpx.HTTPError as error:
        error.add_note(_SENT_NOTE)
        raise


def decode_payment_response(response: httpx.Response) -> SettlementResponse:
    """Read the payment receipt from a response's ``PAYMENT-RESPONSE`` header.

    Args:
        response: The response to a paid request (v1 header names work too).

    Returns:
        The settlement as claimed by the server.

    Raises:
        X402Error: If there is no receipt (for example because the resource was
            free) or it is malformed.

    Example::

        print(decode_payment_response(response).transaction)
    """
    for name in _RESPONSE_HEADERS:
        value = response.headers.get(name)
        if value is not None:
            return _parse_settlement(_decode_header(value, name), name)
    raise X402Error(
        "missing_payment_response", "The response has no PAYMENT-RESPONSE header"
    )


# ============================================================================
# Server side
# ============================================================================


def build_payment_required(
    *,
    url: str,
    amount: int,
    pay_to: PublicKeyLike,
    fee_payer: PublicKeyLike,
    network: str = SOLANA_MAINNET,
    asset: PublicKeyLike | None = None,
    memo: str | None = None,
    transaction_versions: Sequence[int] | None = None,
    max_timeout_seconds: int = 60,
    description: str = "",
    mime_type: str = "application/json",
    error: str | None = None,
    x402_version: int = 2,
) -> PaymentRequired:
    """Build the 402 response that asks for a Solana payment.

    Args:
        url: URL of the paid resource.
        amount: Price in base units (``10_000`` = 0.01 USDC).
        pay_to: Your wallet address. Its associated token account for ``asset``
            must already exist.
        fee_payer: The facilitator's ``feePayer``, from
            :meth:`FacilitatorClient.supported`.
        network: CAIP-2 id. For v1 it is translated to the v1 name.
        asset: Mint; ``None`` means USDC on ``network``.
        memo: Optional payment reference (at most 256 bytes) written on chain.
        transaction_versions: The facilitator's ``transactionVersions``.
        max_timeout_seconds: Time allowed for the payment.
        description: Human-readable description of the resource.
        mime_type: MIME type of the paid response.
        error: Human-readable reason for the 402.
        x402_version: 2 (default), or 1 for old clients.

    Returns:
        A :class:`PaymentRequired`; send its ``headers`` and ``body`` with
        status 402 and keep ``accepts[0]`` to verify the payment.

    Raises:
        X402Error: If the arguments do not form a payable offer.

    Example::

        required = build_payment_required(
            url="https://api.example.com/weather", amount=10_000,
            pay_to=my_wallet, fee_payer=facilitator_fee_payer, network=SOLANA_DEVNET,
        )
        # respond with status 402, required.headers and json=required.body
    """
    if x402_version not in (1, 2):
        raise X402Error("invalid_x402_version", "x402_version must be 1 or 2")
    caip2 = _caip2(_V1_NETWORKS.get(network, network), 2)
    if asset is None:
        asset = _USDC_BY_NETWORK.get(caip2)
        if asset is None:
            raise X402Error(
                "invalid_payment_requirements", f"Pass asset: no USDC on {caip2}"
            )
    extra: dict[str, Any] = {"feePayer": str(_as_key(fee_payer, "fee_payer"))}
    if memo is not None:
        extra["memo"] = memo
    if transaction_versions is not None:
        extra["transactionVersions"] = list(transaction_versions)
    resource: dict[str, Any] | None = {
        "url": url,
        "description": description,
        "mimeType": mime_type,
    }
    wire_network = caip2
    other: dict[str, Any] = {}
    if x402_version == 1:
        names = {value: name for name, value in _V1_NETWORKS.items()}
        if caip2 not in names:
            raise X402Error("invalid_network", f"x402 v1 has no name for {caip2}")
        wire_network = names[caip2]
        other = {"resource": url, "description": description, "mimeType": mime_type}
        resource = None
        error = error or "X-PAYMENT header is required"
    offer = PaymentRequirements(
        scheme="exact",
        network=wire_network,
        amount=amount,
        asset=str(_as_key(asset, "asset")),
        pay_to=str(_as_key(pay_to, "pay_to")),
        max_timeout_seconds=max_timeout_seconds,
        extra=extra,
        x402_version=x402_version,
        resource=resource,
        other=other,
    )
    _payment_terms(offer)
    return PaymentRequired(
        x402_version=x402_version, accepts=(offer,), resource=resource, error=error
    )


def verify_payment_transaction(
    payload: PaymentPayload,
    requirements: PaymentRequirements,
    *,
    mint: TokenMint | None = None,
) -> VerifiedPayment:
    """Check offline that a payment does exactly what the offer asks.

    Checks the payer's signature, the fee payer and its isolation from every
    instruction, the signer set, the instruction layout, the compute budget
    caps, the mint, the recipient's token account, the amount and the memo.
    For Token-2022 mints, pass ``mint`` (fetched from the chain) so extensions
    such as transfer fees and decimals are verified.

    It cannot see chain state. Before trusting the payment a facilitator must
    also simulate it (balance, blockhash, account existence), and must refuse a
    transaction it is already settling.

    Args:
        payload: From :meth:`PaymentPayload.from_headers`.
        requirements: *Your own* offer, never the one echoed by the client.
        mint: Parsed :class:`~solathon.token.TokenMint` from the chain. Required
            when the transfer uses Token-2022, and validated whenever supplied.

    Returns:
        The verified payer, accounts, amount and decoded transaction.

    Raises:
        TypeError: If ``mint`` is supplied and is not a :class:`TokenMint`.
        X402Error: If any check fails; ``reason`` holds the spec's error code.

    Example::

        payment = PaymentPayload.from_headers(request.headers)
        verified = verify_payment_transaction(payment, required.accepts[0])
        print(verified.payer, verified.amount)
    """
    if mint is not None and not isinstance(mint, TokenMint):
        raise TypeError("mint must be a TokenMint")
    terms = _payment_terms(requirements)
    if payload.x402_version != requirements.x402_version:
        raise X402Error("invalid_x402_version", "Payment is for another x402 version")
    if payload.scheme != requirements.scheme:
        raise X402Error("unsupported_scheme", "Payment is for another scheme")
    if payload.network != requirements.network:
        raise X402Error("network_mismatch", "Payment is for another network")
    accepted = payload.accepted
    if payload.x402_version == 2:
        if accepted is None:
            raise X402Error("invalid_payload", "A v2 payment needs `accepted`")
        for name in ("scheme", "network", "amount", "asset", "pay_to"):
            if getattr(accepted, name) != getattr(requirements, name):
                raise X402Error(
                    "invalid_payload", f"accepted.{name} does not match the offer"
                )

    undecodable = "invalid_exact_svm_payload_transaction_could_not_be_decoded"
    try:
        raw = base64.b64decode(payload.transaction, validate=True)
    except (binascii.Error, TypeError, ValueError) as error:
        raise X402Error(undecodable, "Transaction is not valid base64") from error
    if _is_legacy(raw):
        raise X402Error(
            "unsupported_transaction_version", "Legacy transactions are not accepted"
        )
    try:
        transaction = VersionedTransaction.from_buffer(raw)
    except (IndexError, TypeError, ValueError) as error:
        raise X402Error(undecodable, f"Malformed transaction: {error}") from error

    transfer = _check_message(transaction.message, terms)
    if transfer.token_program_id == TOKEN_2022_PROGRAM_ID and mint is None:
        raise X402Error(
            "unsupported_asset",
            "Token-2022 payment verification requires mint= (a parsed TokenMint from "
            "the chain) to verify extensions and decimals",
        )
    if mint is not None:
        if not mint.is_initialized:
            raise X402Error(
                "unsupported_asset", f"{terms.mint} is not an initialized token mint"
            )
        if mint.program_id != transfer.token_program_id:
            raise X402Error(
                "invalid_exact_svm_payload_mint_mismatch",
                "Mint token program does not match the transfer",
            )
        if terms.decimals is not None and mint.decimals != terms.decimals:
            raise X402Error(
                "invalid_payment_requirements",
                f"extra.decimals is {terms.decimals}, the mint has {mint.decimals}",
            )
        if transfer.decimals != mint.decimals:
            raise X402Error(
                "invalid_exact_svm_payload_decimals_mismatch",
                f"Transfer decimals {transfer.decimals} do not match mint decimals "
                f"{mint.decimals}",
            )
        try:
            ensure_transfer_extensions_supported(mint.extensions)
        except ValueError as error:
            raise X402Error(
                "unsupported_asset",
                f"Cannot verify payment with {terms.mint}: {error}",
            ) from error

    if (
        transaction.signatures[1] == DEFAULT_SIGNATURE
        or not transaction.verify_present_signatures()
    ):
        raise X402Error("invalid_exact_svm_payload_signature", "Invalid signature")
    return VerifiedPayment(
        payer=transfer.authority,
        source=transfer.source,
        destination=transfer.destination,
        amount=terms.amount,
        token_program_id=transfer.token_program_id,
        transaction=transaction,
    )


class FacilitatorClient:
    """Client for a facilitator, the service that checks and submits payments.

    Args:
        url: Base URL, for example ``"https://x402.org/facilitator"``. HTTPS is
            required except on a loopback address.
        http_client: Optional ``httpx.Client`` to use, for example one with
            authentication. You close it yourself.
        timeout: Timeout in seconds when no ``http_client`` is given. Settling
            waits for on-chain confirmation, so keep it generous.

    Example::

        with FacilitatorClient("https://x402.org/facilitator") as facilitator:
            if facilitator.verify(payment, requirements).is_valid:
                settlement = facilitator.settle(payment, requirements)
    """

    def __init__(
        self,
        url: str,
        *,
        http_client: httpx.Client | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._url = _facilitator_url(url)
        self._owned = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout)

    def __enter__(self) -> FacilitatorClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP client, unless you supplied it.

        Example::

            facilitator.close()
        """
        if self._owned:
            self._http.close()

    def verify(
        self, payload: PaymentPayload, requirements: PaymentRequirements
    ) -> VerifyResponse:
        """Ask whether a payment would settle. Moves no funds.

        Args:
            payload: The client's payment.
            requirements: Your own offer.

        Returns:
            The facilitator's verdict.

        Raises:
            X402Error: If the answer is not a valid verify response.
            httpx.HTTPError: If the request fails.

        Example::

            facilitator.verify(payment, requirements).is_valid
        """
        response = self._http.post(
            f"{self._url}/verify",
            json=_facilitator_body(payload, requirements),
            follow_redirects=False,
        )
        return _parse_verify(response)

    def settle(
        self, payload: PaymentPayload, requirements: PaymentRequirements
    ) -> SettlementResponse:
        """Have the facilitator co-sign and submit a payment. Moves funds.

        Never retried automatically. After a timeout, or with
        ``error_reason == "settlement_pending"``, the payment may have landed.

        Args:
            payload: The client's payment.
            requirements: Your own offer.

        Returns:
            The outcome; check ``success``.

        Raises:
            X402Error: If the answer is not a valid settlement response.
            httpx.HTTPError: If the request fails.

        Example::

            settlement = facilitator.settle(payment, requirements)
            headers = {"PAYMENT-RESPONSE": settlement.header_value}
        """
        response = self._http.post(
            f"{self._url}/settle",
            json=_facilitator_body(payload, requirements),
            follow_redirects=False,
        )
        return _parse_settle(response, requirements)

    def supported(self) -> dict[str, Any]:
        """List what the facilitator supports, including its ``feePayer``.

        Returns:
            The ``/supported`` JSON: ``kinds``, ``extensions`` and ``signers``.

        Raises:
            X402Error: If the answer is malformed.
            httpx.HTTPError: If the request fails.

        Example::

            fee_payer = next(
                kind["extra"]["feePayer"]
                for kind in facilitator.supported()["kinds"]
                if kind["network"] == SOLANA_DEVNET and kind["scheme"] == "exact"
            )
        """
        return _parse_supported(
            self._http.get(f"{self._url}/supported", follow_redirects=False)
        )


class AsyncFacilitatorClient:
    """Async version of :class:`FacilitatorClient`.

    Args:
        url: Base URL of the facilitator.
        http_client: Optional ``httpx.AsyncClient``. You close it yourself.
        timeout: Timeout in seconds when no ``http_client`` is given.

    Example::

        async with AsyncFacilitatorClient(url) as facilitator:
            settlement = await facilitator.settle(payment, requirements)
    """

    def __init__(
        self,
        url: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._url = _facilitator_url(url)
        self._owned = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=timeout)

    async def __aenter__(self) -> AsyncFacilitatorClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the HTTP client, unless you supplied it.

        Example::

            await facilitator.aclose()
        """
        if self._owned:
            await self._http.aclose()

    async def verify(
        self, payload: PaymentPayload, requirements: PaymentRequirements
    ) -> VerifyResponse:
        """Ask whether a payment would settle; see :meth:`FacilitatorClient.verify`.

        Args:
            payload: The client's payment.
            requirements: Your own offer.

        Returns:
            The facilitator's verdict.

        Raises:
            X402Error: If the answer is not a valid verify response.
            httpx.HTTPError: If the request fails.

        Example::

            (await facilitator.verify(payment, requirements)).is_valid
        """
        response = await self._http.post(
            f"{self._url}/verify",
            json=_facilitator_body(payload, requirements),
            follow_redirects=False,
        )
        return _parse_verify(response)

    async def settle(
        self, payload: PaymentPayload, requirements: PaymentRequirements
    ) -> SettlementResponse:
        """Submit a payment; see :meth:`FacilitatorClient.settle`. Moves funds.

        Args:
            payload: The client's payment.
            requirements: Your own offer.

        Returns:
            The outcome; check ``success``.

        Raises:
            X402Error: If the answer is not a valid settlement response.
            httpx.HTTPError: If the request fails.

        Example::

            settlement = await facilitator.settle(payment, requirements)
        """
        response = await self._http.post(
            f"{self._url}/settle",
            json=_facilitator_body(payload, requirements),
            follow_redirects=False,
        )
        return _parse_settle(response, requirements)

    async def supported(self) -> dict[str, Any]:
        """List what the facilitator supports; see :meth:`FacilitatorClient.supported`.

        Returns:
            The ``/supported`` JSON: ``kinds``, ``extensions`` and ``signers``.

        Raises:
            X402Error: If the answer is malformed.
            httpx.HTTPError: If the request fails.

        Example::

            kinds = (await facilitator.supported())["kinds"]
        """
        return _parse_supported(
            await self._http.get(f"{self._url}/supported", follow_redirects=False)
        )


# ============================================================================
# Payment terms and transaction checks
# ============================================================================


@dataclass(frozen=True, slots=True)
class _Terms:
    """Validated payment terms: everything the transaction depends on."""

    network: str
    mint: PublicKey
    pay_to: PublicKey
    fee_payer: PublicKey
    amount: int
    memo: str | None
    versions: frozenset[int]
    recent_blockhash: str | None
    decimals: int | None


@dataclass(frozen=True, slots=True)
class _Transfer:
    source: PublicKey
    destination: PublicKey
    authority: PublicKey
    token_program_id: PublicKey
    decimals: int


def _payment_terms(requirements: PaymentRequirements) -> _Terms:
    """Validate an offer in full, refusing whatever cannot be honoured."""
    bad = "invalid_payment_requirements"
    if requirements.scheme != "exact":
        raise X402Error(
            "unsupported_scheme", f"Unsupported scheme {requirements.scheme!r}"
        )
    network = requirements.caip2_network
    for name in ("asset", "pay_to"):
        if not isinstance(getattr(requirements, name), str):
            raise X402Error(bad, f"{name} must be a string")
    amount = requirements.amount
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise X402Error(bad, "amount must be an integer")
    if not 0 < amount <= _U64_MAX:
        raise X402Error(bad, "amount must be positive and fit in u64")
    extra = requirements.extra
    if not isinstance(extra, dict) or not isinstance(extra.get("feePayer"), str):
        raise X402Error(
            "invalid_exact_svm_payload_missing_fee_payer", "extra.feePayer is missing"
        )
    unknown = sorted(set(extra) - _TERM_KEYS - _INFORMATIONAL_KEYS)
    if unknown:
        raise X402Error(
            "unsupported_extra",
            f"Unknown extra fields may change the payment: {unknown}",
        )
    if extra.get("splits") not in (None, []):
        raise X402Error("unsupported_extra", "extra.splits is not supported")
    if extra.get("ataCreationRequired") not in (None, False):
        raise X402Error("unsupported_extra", "extra.ataCreationRequired not supported")
    if extra.get("assetTransferMethod") not in (None, "default"):
        raise X402Error("unsupported_extra", "Unsupported extra.assetTransferMethod")
    if extra.get("paymentFlow") not in (None, "authorization", "upfront"):
        raise X402Error("unsupported_extra", "Unsupported extra.paymentFlow")

    decimals = extra.get("decimals")
    if decimals is not None and (type(decimals) is not int or not 0 <= decimals <= 255):
        raise X402Error(bad, "extra.decimals must be an integer from 0 to 255")

    memo = extra.get("memo")
    if memo is not None and not isinstance(memo, str):
        raise X402Error(bad, "extra.memo must be a string")
    if memo:
        try:
            memo_size = len(memo.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise X402Error(bad, "extra.memo is not valid UTF-8") from error
        if memo_size > _MAX_MEMO_BYTES:
            raise X402Error(bad, f"extra.memo exceeds {_MAX_MEMO_BYTES} bytes")

    versions = extra.get("transactionVersions", [0])
    if (
        not isinstance(versions, list)
        or not versions
        or any(
            type(version) is not int or version not in (0, 1) for version in versions
        )
    ):
        raise X402Error(
            "unsupported_transaction_version",
            "extra.transactionVersions must list the integers 0 and/or 1",
        )

    # The spec says to ignore a malformed blockhash hint and fetch one instead.
    hint = extra.get("recentBlockhash")
    try:
        blockhash = str(PublicKey(hint)) if isinstance(hint, str) else None
    except ValueError:
        blockhash = None

    return _Terms(
        network=network,
        mint=_as_key(requirements.asset, "asset"),
        pay_to=_as_key(requirements.pay_to, "payTo"),
        fee_payer=_as_key(extra["feePayer"], "extra.feePayer"),
        amount=amount,
        memo=memo or None,
        versions=frozenset(versions),
        recent_blockhash=blockhash,
        decimals=decimals,
    )


def _plan(payer: Keypair, requirements: PaymentRequirements, max_amount: int) -> _Terms:
    """Do every check that needs no network access."""
    if not isinstance(payer, Keypair):
        raise TypeError("payer must be a Keypair")
    if not isinstance(requirements, PaymentRequirements):
        raise TypeError("requirements must be a PaymentRequirements")
    _check_max_amount(max_amount)
    terms = _payment_terms(requirements)
    if terms.amount > max_amount:
        raise X402Error(
            "amount_exceeds_maximum",
            f"Price {terms.amount} is above max_amount {max_amount}",
        )
    if terms.fee_payer == payer.public_key:
        raise X402Error(
            "invalid_payment_requirements",
            "extra.feePayer is the payer: the signature would authorize the whole "
            "transaction",
        )
    if terms.pay_to == payer.public_key:
        raise X402Error("invalid_payment_requirements", "payTo is the payer")
    try:
        json.dumps(
            requirements.to_dict(), separators=(",", ":"), allow_nan=False
        ).encode("ascii")
        if requirements.x402_version == 2:
            for field_value in (requirements.resource, requirements.extensions):
                if field_value is not None:
                    json.dumps(
                        field_value, separators=(",", ":"), allow_nan=False
                    ).encode("ascii")
    except (TypeError, UnicodeEncodeError, ValueError) as error:
        raise X402Error(
            "invalid_payment_requirements",
            f"Offer metadata cannot be serialized cleanly as JSON: {error}",
        ) from error
    return terms


def _check_cluster(terms: _Terms, genesis_hash: object) -> None:
    connected = _network_of(genesis_hash)
    if connected != terms.network:
        raise X402Error(
            "invalid_network",
            f"The offer is for {terms.network} but the RPC client is on {connected}",
        )


def _check_mint(terms: _Terms, mint: TokenMint | None) -> TokenMint:
    if mint is None or not mint.is_initialized:
        raise _not_a_mint(terms)
    if terms.decimals is not None and terms.decimals != mint.decimals:
        raise X402Error(
            "invalid_payment_requirements",
            f"extra.decimals is {terms.decimals}, the mint has {mint.decimals}",
        )
    return mint


def _sign_payment(
    payer: Keypair,
    requirements: PaymentRequirements,
    terms: _Terms,
    mint: TokenMint,
    blockhash: str,
) -> PaymentPayload:
    """Compile the transaction, check it like a facilitator would, then sign it."""
    program = mint.program_id
    source = get_associated_token_address(payer.public_key, terms.mint, program)
    destination = get_associated_token_address(terms.pay_to, terms.mint, program)
    try:
        transfer = transfer_checked(
            source,
            terms.mint,
            destination,
            payer.public_key,
            terms.amount,
            mint.decimals,
            token_program_id=program,
            extensions=mint.extensions,
        )
    except ValueError as error:
        raise X402Error(
            "unsupported_asset", f"Cannot pay with {terms.mint}: {error}"
        ) from error
    memo = create_memo(terms.memo or os.urandom(16).hex())
    instructions: list[Instruction] = [transfer, memo]
    limit = _compute_unit_limit(terms.memo)
    message: VersionedMessage
    if 1 in terms.versions:
        fee = -(-limit * _COMPUTE_UNIT_PRICE // 1_000_000)
        message = MessageV1.compile(
            terms.fee_payer,
            instructions,
            blockhash,
            TransactionConfig(
                priority_fee=fee,
                compute_unit_limit=limit,
                loaded_accounts_data_size_limit=_LOADED_ACCOUNTS_DATA_SIZE_LIMIT,
            ),
        )
    else:
        message = MessageV0.compile(
            terms.fee_payer,
            [
                set_compute_unit_limit(limit),
                set_compute_unit_price(_COMPUTE_UNIT_PRICE),
                *instructions,
            ],
            blockhash,
        )
    checked = _check_message(message, terms)
    if (checked.authority, checked.source) != (payer.public_key, source):
        raise X402Error("invalid_payload", "The payment has an unexpected payer")
    transaction = VersionedTransaction(message, [payer])
    unsigned_wire = transaction.serialize(require_all_signatures=False)
    is_v2 = requirements.x402_version == 2
    candidate = PaymentPayload(
        x402_version=requirements.x402_version,
        scheme=requirements.scheme,
        network=requirements.network,
        transaction=base64.b64encode(unsigned_wire).decode("ascii"),
        accepted=requirements if is_v2 else None,
        resource=requirements.resource if is_v2 else None,
        extensions=requirements.extensions if is_v2 else None,
    )
    try:
        _encode_header(candidate.to_dict())
    except (TypeError, UnicodeEncodeError, ValueError) as error:
        raise X402Error(
            "invalid_payment_requirements",
            f"Offer metadata cannot be serialized within header limits: {error}",
        ) from error
    transaction.sign()
    wire = transaction.serialize(require_all_signatures=False)
    return PaymentPayload(
        x402_version=requirements.x402_version,
        scheme=requirements.scheme,
        network=requirements.network,
        transaction=base64.b64encode(wire).decode("ascii"),
        accepted=requirements if is_v2 else None,
        resource=requirements.resource if is_v2 else None,
        extensions=requirements.extensions if is_v2 else None,
    )


def _compute_unit_limit(memo: str | None) -> int:
    """Estimate the limit: the Memo program logs, and pays for, every character.

    Measured on Agave 2.3: 19,249 units with a nonce and 97,929 with 256 ASCII
    characters. Non-ASCII text costs up to thousands per character. A higher
    limit is nearly free at this price (400,000 units cost one lamport).
    """
    if memo is None:
        return 40_000
    if memo.isascii() and memo.isprintable():
        return 40_000 + 400 * len(memo)
    return _MAX_COMPUTE_UNITS


def _check_message(message: VersionedMessage, terms: _Terms) -> _Transfer:
    """Apply the spec's static layout ("Path 1") rules to a message.

    Stricter than the reference: lookup tables, extra signers, multisig accounts
    and overpayment are refused as well.
    """
    prefix = "invalid_exact_svm_payload_"
    if message.VERSION not in terms.versions:
        raise X402Error(
            "unsupported_transaction_version",
            f"Transaction version {message.VERSION} is not accepted",
        )
    if message.address_table_lookups:
        raise X402Error(
            "invalid_exact_svm_smart_wallet_alt_resolution_not_available",
            "Address lookup tables are not accepted",
        )
    keys = message.static_account_keys
    if len(set(keys)) != len(keys):
        raise X402Error("invalid_payload", "Transaction repeats an account key")
    if not keys or keys[0] != terms.fee_payer:
        raise X402Error(
            "invalid_payload", "The transaction fee payer is not extra.feePayer"
        )
    if message.header.num_required_signatures != 2:
        raise X402Error(
            "invalid_payload", "Only the fee payer and the token payer may sign"
        )

    transfer: _Transfer | None = None
    memos: list[bytes] = []
    limit = price = None
    for instruction in message.instructions:
        program = keys[instruction.program_id_index]
        accounts = [keys[index] for index in instruction.accounts]
        data = bytes(instruction.data)
        kind = data[0] if data else None
        if program == terms.fee_payer or terms.fee_payer in accounts:
            raise X402Error(
                f"{prefix}transaction_fee_payer_transferring_funds",
                "The fee payer appears in an instruction",
            )
        if program == _LIGHTHOUSE_PROGRAM_ID:
            # Wallets add assertions (2-17). Variants 0 and 1 can write memory.
            if kind is None or not 2 <= kind <= 17:
                raise X402Error(
                    f"{prefix}invalid_lighthouse_instruction",
                    "Only Lighthouse assertions are accepted",
                )
        elif program == COMPUTE_BUDGET_PROGRAM_ID:
            if message.VERSION == 1:
                raise X402Error(
                    f"{prefix}transaction_v1_compute_budget_instruction",
                    "Version 1 transactions carry the compute budget in the header",
                )
            in_order = transfer is None and price is None
            if kind == 2 and len(data) == 5 and in_order and limit is None:
                limit = int.from_bytes(data[1:], "little")
            elif kind == 3 and len(data) == 9 and in_order and limit is not None:
                price = int.from_bytes(data[1:], "little")
            else:
                raise _bad_order("compute budget")
        elif program in TOKEN_PROGRAM_IDS:
            if kind != 12 or len(data) != 10 or len(accounts) != 4:
                raise X402Error(
                    f"{prefix}no_transfer_instruction",
                    "The only token instruction accepted is a plain TransferChecked",
                )
            if transfer is not None or (message.VERSION == 0 and price is None):
                raise _bad_order("transfer")
            source, mint, destination, authority = accounts
            if mint != terms.mint:
                raise X402Error(f"{prefix}mint_mismatch", "Payment uses another mint")
            expected = get_associated_token_address(terms.pay_to, mint, program)
            if destination != expected or source == destination:
                raise X402Error(
                    f"{prefix}recipient_mismatch", "Payment goes to another account"
                )
            if int.from_bytes(data[1:9], "little") != terms.amount:
                raise X402Error(
                    f"{prefix}amount_mismatch", "Payment is for another amount"
                )
            if authority != keys[1]:
                raise X402Error("invalid_payload", "The token payer does not sign")
            if not (
                message.is_account_writable(instruction.accounts[0])
                and message.is_account_writable(instruction.accounts[2])
            ):
                raise X402Error(
                    "invalid_payload",
                    "Source and destination token accounts must be writable",
                )
            decimals = data[9]
            if terms.decimals is not None and decimals != terms.decimals:
                raise X402Error(
                    f"{prefix}decimals_mismatch",
                    f"Transfer decimals {decimals} do not match extra.decimals "
                    f"{terms.decimals}",
                )
            transfer = _Transfer(source, destination, authority, program, decimals)
        elif program == MEMO_PROGRAM_ID:
            if transfer is None:
                raise _bad_order("memo")
            memos.append(data)
        else:
            raise X402Error(
                f"{prefix}unknown_instruction", f"Program {program} is not accepted"
            )
    if transfer is None:
        raise X402Error(f"{prefix}no_transfer_instruction", "There is no transfer")
    if terms.memo is not None:
        if len(memos) != 1:
            raise X402Error(f"{prefix}memo_count", "Expected exactly one memo")
        if memos[0] != terms.memo.encode("utf-8"):
            raise X402Error(f"{prefix}memo_mismatch", "Memo is not extra.memo")

    price_too_high = False
    if isinstance(message, MessageV1):
        config = message.config
        limit = config.compute_unit_limit
        if config.heap_size is not None:
            raise X402Error(
                f"{prefix}transaction_v1_heap_size", "A heap request is not accepted"
            )
        if not config.loaded_accounts_data_size_limit:
            raise X402Error(
                f"{prefix}transaction_loaded_accounts_data_size_limit_missing",
                "loadedAccountsDataSizeLimit is not set",
            )
        price_too_high = (
            config.priority_fee or 0
        ) * 1_000_000 > _MAX_COMPUTE_UNIT_PRICE * (limit or 0)
    else:
        price_too_high = price is None or price > _MAX_COMPUTE_UNIT_PRICE
    if not limit:
        raise X402Error(
            f"{prefix}transaction_instructions_compute_limit_instruction",
            "There is no compute unit limit",
        )
    if limit > _MAX_COMPUTE_UNITS:
        raise X402Error(
            f"{prefix}transaction_instructions_compute_limit_instruction_too_high",
            f"Compute unit limit is above {_MAX_COMPUTE_UNITS}",
        )
    if price_too_high:
        raise X402Error(
            f"{prefix}transaction_instructions_compute_price_instruction_too_high",
            "Priority fee is above 5 lamports per compute unit",
        )
    return transfer


def _bad_order(what: str) -> X402Error:
    return X402Error(
        "invalid_exact_svm_payload_transaction_instructions_order",
        f"Malformed, repeated or misplaced {what} instruction",
    )


def _is_legacy(raw: bytes) -> bool:
    """Whether wire bytes hold a transaction without a version prefix."""
    if not raw or raw[0] & 0x80:
        return False
    offset = 1 + 64 * raw[0]
    return offset < len(raw) and not raw[offset] & 0x80


# ============================================================================
# RPC results
# ============================================================================


def _result(client: Client | AsyncClient, value: Any) -> Any:
    """Unwrap a raw envelope from a client created with clean_response=False."""
    return value if client.clean_response else unwrap_rpc_response(value)


def _network_of(genesis_hash: object) -> str:
    if not isinstance(genesis_hash, str) or not _SOLANA_CAIP2.fullmatch(
        f"solana:{genesis_hash[:32]}"
    ):
        raise X402Error("invalid_network", "RPC returned a malformed genesis hash")
    return f"solana:{genesis_hash[:32]}"


def _call_mint(client: Client, terms: _Terms) -> TokenMint | None:
    try:
        return client.get_token_mint(terms.mint, commitment="confirmed")
    except RPCRequestError:
        raise
    except ValueError as error:
        raise _not_a_mint(terms) from error


def _not_a_mint(terms: _Terms) -> X402Error:
    return X402Error(
        "unsupported_asset", f"{terms.mint} is not a token mint on {terms.network}"
    )


def _is_valid(client: Client | AsyncClient, response: Any) -> bool:
    # A supplied blockhash is only used if *our* cluster knows it. Otherwise a
    # server could name devnet but slip in a mainnet blockhash, and collect the
    # signed transfer on mainnet for a mint that exists on both (wrapped SOL).
    value = _result(client, response)
    if isinstance(value, dict):
        value = value.get("value")
    return value is True


def _blockhash(client: Client | AsyncClient, response: Any) -> str:
    if isinstance(response, BlockHash):
        return response.blockhash
    value = _result(client, response)
    blockhash = value["value"]["blockhash"]
    return str(PublicKey(blockhash))


# ============================================================================
# HTTP
# ============================================================================

_SENT_NOTE = (
    "The x402 payment was already sent when this error occurred. It may have been "
    "settled: check the payer's token account on chain before paying again."
)


def _send_kwargs(request_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Move the arguments of ``send`` out of those of ``build_request``."""
    if request_kwargs.pop("follow_redirects", False):
        raise ValueError("pay_and_fetch does not follow redirects; pass the final URL")
    kwargs: dict[str, Any] = {"follow_redirects": False}
    if "auth" in request_kwargs:
        kwargs["auth"] = request_kwargs.pop("auth")
    return kwargs


def _check_request(request: httpx.Request) -> None:
    _require_secure(request.url)
    for name in _PAYMENT_HEADERS.values():
        if name in request.headers:
            raise ValueError(f"The request already has a {name} header")


def _paid_request(request: httpx.Request, payment: PaymentPayload) -> httpx.Request:
    headers = request.headers.copy()
    # httpx sets these again for the buffered body.
    for name in ("content-length", "transfer-encoding"):
        if name in headers:
            del headers[name]
    headers[payment.header_name] = payment.header_value
    return httpx.Request(
        request.method,
        request.url,
        headers=headers,
        content=request.content,
        extensions=request.extensions,
    )


def _require_secure(url: httpx.URL) -> None:
    if url.scheme == "https" and url.host:
        return
    if url.scheme == "http":
        if url.host == "localhost":
            return
        try:
            if ipaddress.ip_address(url.host).is_loopback:
                return
        except ValueError:
            pass
    raise X402Error(
        "insecure_url", "x402 needs an HTTPS URL: over HTTP anyone could change payTo"
    )


def _facilitator_url(url: str) -> str:
    _require_secure(httpx.URL(url))
    return url.rstrip("/")


def _facilitator_body(
    payload: PaymentPayload, requirements: PaymentRequirements
) -> dict[str, Any]:
    if payload.x402_version != requirements.x402_version:
        raise X402Error("invalid_x402_version", "Payment is for another x402 version")
    return {
        "x402Version": payload.x402_version,
        "paymentPayload": payload.to_dict(),
        "paymentRequirements": requirements.to_dict(),
    }


def _facilitator_json(
    response: httpx.Response, where: str, flag: str
) -> dict[str, Any]:
    """Read an answer. Error statuses may still carry a negative result."""
    try:
        data = _load_json(response.content, where)
    except X402Error:
        if response.status_code == 200:
            raise
        data = {}
    if response.status_code != 200 and data.get(flag) is not False:
        raise X402Error(
            "facilitator_error",
            f"{where} answered HTTP {response.status_code}: {response.text[:200]!r}",
        )
    return data


def _parse_verify(response: httpx.Response) -> VerifyResponse:
    where = "Facilitator /verify"
    data = _facilitator_json(response, where, "isValid")
    return VerifyResponse(
        is_valid=_get(data, "isValid", bool, where),
        payer=_get(data, "payer", str, where, optional=True),
        invalid_reason=_get(data, "invalidReason", str, where, optional=True),
        invalid_message=_get(data, "invalidMessage", str, where, optional=True),
    )


def _parse_settle(
    response: httpx.Response, requirements: PaymentRequirements | None = None
) -> SettlementResponse:
    where = "Facilitator /settle"
    return _parse_settlement(
        _facilitator_json(response, where, "success"),
        where,
        requirements=requirements,
    )


def _parse_supported(response: httpx.Response) -> dict[str, Any]:
    where = "Facilitator /supported"
    data = _facilitator_json(response, where, "")
    if not all(isinstance(kind, dict) for kind in _get(data, "kinds", list, where)):
        raise X402Error("malformed_message", f"{where}: kinds must hold objects")
    return data


def _normalize_network(network: str, where: str) -> str:
    resolved = _V1_NETWORKS.get(network, network)
    if isinstance(resolved, str) and _SOLANA_CAIP2.fullmatch(resolved):
        return resolved
    raise X402Error(
        "invalid_network", f"{where}: not a supported Solana network: {network!r}"
    )


def _parse_settlement(
    data: dict[str, Any],
    where: str,
    *,
    requirements: PaymentRequirements | None = None,
) -> SettlementResponse:
    success = _get(data, "success", bool, where)
    transaction = _get(data, "transaction", str, where)
    network = _get(data, "network", str, where)
    amount_raw = _get(data, "amount", str, where, optional=True)
    amount = None if amount_raw is None else _parse_amount(amount_raw, where)
    if success:
        try:
            sig = Signature.from_string(transaction)
        except (TypeError, ValueError) as error:
            raise X402Error(
                "malformed_message", f"{where}: invalid transaction signature"
            ) from error
        if sig._bytes == DEFAULT_SIGNATURE:
            raise X402Error(
                "malformed_message",
                f"{where}: transaction signature cannot be all zeros",
            )
        normalized = _normalize_network(network, where)
        if requirements is not None:
            if normalized != requirements.caip2_network:
                raise X402Error(
                    "network_mismatch",
                    f"{where}: settlement network {network!r} does not match "
                    f"{requirements.network!r}",
                )
            if amount is not None and amount != requirements.amount:
                raise X402Error(
                    "invalid_payload",
                    f"{where}: settled amount {amount} does not match "
                    f"{requirements.amount}",
                )
    elif transaction != "":
        try:
            Signature.from_string(transaction)
        except (TypeError, ValueError) as error:
            raise X402Error(
                "malformed_message", f"{where}: invalid transaction signature"
            ) from error
    return SettlementResponse(
        success=success,
        transaction=transaction,
        network=network,
        payer=_get(data, "payer", str, where, optional=True),
        error_reason=_get(data, "errorReason", str, where, optional=True),
        error_message=_get(data, "errorMessage", str, where, optional=True),
        amount=amount,
        extensions=_get(data, "extensions", dict, where, optional=True),
    )


# ============================================================================
# Wire parsing
# ============================================================================


def _parse_requirements(
    data: dict[str, Any],
    version: int,
    resource: dict[str, Any] | None,
    extensions: dict[str, Any] | None,
) -> PaymentRequirements:
    where = "Payment requirements"
    amount_key = "amount" if version == 2 else "maxAmountRequired"
    return PaymentRequirements(
        scheme=_get(data, "scheme", str, where),
        network=_get(data, "network", str, where),
        amount=_parse_amount(_get(data, amount_key, str, where), where),
        asset=_get(data, "asset", str, where),
        pay_to=_get(data, "payTo", str, where),
        max_timeout_seconds=_get(data, "maxTimeoutSeconds", int, where),
        extra=_get(data, "extra", dict, where, optional=True),
        x402_version=version,
        resource=resource,
        extensions=extensions,
        other={
            key: value
            for key, value in data.items()
            if key not in _REQUIREMENT_KEYS and key != amount_key
        },
    )


def _parse_amount(value: str, where: str) -> int:
    # The length bound comes first: int() refuses huge strings by itself.
    if len(value) > 20 or not _CANONICAL_AMOUNT.fullmatch(value):
        raise X402Error(
            "malformed_message", f"{where}: {value[:40]!r} is not a base-unit amount"
        )
    return int(value)


def _get(
    data: Mapping[str, Any],
    key: str,
    expected: type,
    where: str,
    *,
    optional: bool = False,
) -> Any:
    """Read a field with an exact JSON type (so ``true`` is not a number)."""
    value = data.get(key)
    if value is None and optional:
        return None
    if type(value) is not expected:
        problem = "is missing" if key not in data else f"must be {expected.__name__}"
        raise X402Error("malformed_message", f"{where}: {key} {problem}")
    return value


def _check_version(data: Mapping[str, Any], version: int, where: str) -> None:
    if _get(data, "x402Version", int, where) != version:
        raise X402Error(
            "invalid_x402_version",
            f"{where}: expected x402Version {version}, got {data['x402Version']}",
        )


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """Look up a header case-insensitively in any kind of mapping."""
    values = [value for key, value in headers.items() if key.lower() == name.lower()]
    if len(values) > 1:
        raise X402Error("malformed_message", f"Repeated {name} header")
    return values[0] if values else None


def _encode_header(data: dict[str, Any]) -> str:
    try:
        text = json.dumps(data, separators=(",", ":"), allow_nan=False)
        raw = text.encode("ascii")
    except (TypeError, UnicodeEncodeError, ValueError) as error:
        raise X402Error(
            "malformed_message", f"Header is not valid JSON: {error}"
        ) from error
    encoded = base64.b64encode(raw).decode("ascii")
    if len(encoded) > _MAX_HEADER_BYTES:
        raise X402Error(
            "malformed_message", f"Encoded header exceeds {_MAX_HEADER_BYTES} bytes"
        )
    return encoded


def _decode_header(value: str, name: str) -> dict[str, Any]:
    if len(value) > _MAX_HEADER_BYTES:
        raise X402Error(
            "malformed_message", f"{name} exceeds {_MAX_HEADER_BYTES} bytes"
        )
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, TypeError, ValueError) as error:
        raise X402Error("malformed_message", f"{name} is not valid base64") from error
    return _load_json(raw, name)


def _load_json(raw: bytes | str, where: str) -> dict[str, Any]:
    if len(raw) > _MAX_BODY_BYTES or (
        isinstance(raw, str)
        and len(raw.encode("utf-8", errors="replace")) > _MAX_BODY_BYTES
    ):
        raise X402Error("malformed_message", f"{where} exceeds {_MAX_BODY_BYTES} bytes")
    try:
        data = json.loads(
            raw,
            parse_constant=_reject_constant,
            parse_float=_parse_finite_float,
            object_pairs_hook=_no_duplicate_keys,
        )
    except (RecursionError, ValueError) as error:
        raise X402Error("malformed_message", f"{where} is not valid JSON") from error
    if not isinstance(data, dict):
        raise X402Error("malformed_message", f"{where} is not a JSON object")
    return data


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse_finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON float: {raw!r}")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _caip2(network: str, version: int) -> str:
    """Normalize a network id, refusing anything but a Solana cluster."""
    if version == 1:
        resolved = _V1_NETWORKS.get(network)
        if resolved is not None:
            return resolved
    elif isinstance(network, str) and _SOLANA_CAIP2.fullmatch(network):
        return network
    raise X402Error("invalid_network", f"Not a supported Solana network: {network!r}")


def _as_key(value: PublicKeyLike, name: str) -> PublicKey:
    try:
        return PublicKey(value)
    except (TypeError, ValueError) as error:
        raise X402Error(
            "invalid_payment_requirements", f"{name} is not a valid address"
        ) from error


def _check_max_amount(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_amount must be an integer number of base units")
    if value < 0:
        raise ValueError("max_amount cannot be negative")


def _unique(payment_required: PaymentRequired) -> list[str]:
    return list(dict.fromkeys(payment_required.other_networks))


__all__ = [
    "SOLANA_DEVNET",
    "SOLANA_MAINNET",
    "SOLANA_TESTNET",
    "USDC_DEVNET",
    "USDC_MAINNET",
    "AsyncFacilitatorClient",
    "FacilitatorClient",
    "PaymentPayload",
    "PaymentRequired",
    "PaymentRequirements",
    "SettlementResponse",
    "VerifiedPayment",
    "VerifyResponse",
    "X402Error",
    "build_payment_required",
    "create_payment",
    "create_payment_async",
    "decode_payment_response",
    "parse_payment_required",
    "pay_and_fetch",
    "pay_and_fetch_async",
    "select_requirements",
    "verify_payment_transaction",
]
