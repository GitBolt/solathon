"""Tests for ``solathon.x402``.

``REFERENCE`` holds transactions built by the reference Python package
(``x402[svm]`` 2.32.0) for the fixed keys, blockhash and nonce below.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import os
import shutil
import socket
import subprocess
import time

import httpx
import pytest

import solathon.x402 as x402
from solathon import (
    AsyncClient,
    Client,
    Keypair,
    MessageV0,
    MessageV1,
    PublicKey,
    Signature,
    TransactionConfig,
    VersionedTransaction,
)
from solathon.core.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solathon.core.instructions import (
    AccountMeta,
    Instruction,
    create_account,
    create_memo,
    transfer,
)
from solathon.token import (
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TokenMint,
    create_associated_token_account,
    get_associated_token_address,
    initialize_mint2,
    mint_to_checked,
    parse_mint,
    transfer_checked,
)
from solathon.utils import RPCRequestError
from solathon.x402 import (
    SOLANA_DEVNET,
    SOLANA_MAINNET,
    SOLANA_TESTNET,
    USDC_DEVNET,
    USDC_MAINNET,
    AsyncFacilitatorClient,
    FacilitatorClient,
    PaymentPayload,
    SettlementResponse,
    X402Error,
    build_payment_required,
    create_payment,
    create_payment_async,
    decode_payment_response,
    parse_payment_required,
    pay_and_fetch,
    pay_and_fetch_async,
    select_requirements,
    verify_payment_transaction,
)

PAYER = Keypair.from_seed(bytes(range(32)))
FEE_PAYER = Keypair.from_seed(bytes([7]) * 32)
PAYEE = Keypair.from_seed(bytes([9]) * 32).public_key
BLOCKHASH = str(PublicKey(bytes([3]) * 32))
HINTED_BLOCKHASH = str(PublicKey(bytes([4]) * 32))
NONCE = bytes(range(16))
# getGenesisHash of the public clusters, read on 2026-12-27.
GENESIS = {
    SOLANA_MAINNET: "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",
    SOLANA_DEVNET: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG",
    SOLANA_TESTNET: "4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY",
}
URL = "https://api.test/weather"

REFERENCE = {
    "spl-v0-nonce-rpc": (
        "AgAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAACYSvcgR5p+4sLC/D3Z8i9BEd1axFyezlVD9MYOkvsPJieNpH/3y9WN3Az15NIs1IVM"
        "E3QcUakrwJ79u9ceHCYGgAIBBAjqSmxj4pxSCr71UHsTLsX5lUd2rr6+e5JCHuppFEbSLAOhB7/z"
        "zhC+HXDdGOdLwJln5NYwm6UNXx3chmQSVTG4CcGtVjr09OcKPR/pHmD/8JpHpzY093Kxjt9k/rkX"
        "7uig3eckGAKbWzblZkntU3I4uJtMNvWdrRZbqCD+Ak9AkwMGRm/lIRcy/+ytunLDm+e8jOW7xfcS"
        "ayxDmzpAAAAABUpTWpkpIQZNJOhxYNo4fHw1td28kruB5B+oQEEFRI0G3fbh12Whk9nL4UbO63ms"
        "HLSF7V9bN5E6jPWFfv8AqTtELLORIVfxOpM9ATQoLQMrX/7NAaLb8bd5BgjfAC6nAwMDAwMDAwMD"
        "AwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMEBAAFAiBOAAAEAAkDAQAAAAAAAAAGBAMHAgEKDDkwAAAA"
        "AAAABgUAIDAwMDEwMjAzMDQwNTA2MDcwODA5MGEwYjBjMGQwZTBmAA=="
    ),
    "spl-v1-memo-hint": (
        "gQIBAw8AAAAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAIH6kpsY+KcUgq+9VB7Ey7F"
        "+ZVHdq6+vnuSQh7qaRRG0iwDoQe/884Qvh1w3RjnS8CZZ+TWMJulDV8d3IZkElUxuAnBrVY69PTn"
        "Cj0f6R5g//CaR6c2NPdysY7fZP65F+7ooN3nJBgCm1s25WZJ7VNyOLibTDb1na0WW6gg/gJPQJMF"
        "SlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjQbd9uHXZaGT2cvhRs7reawctIXtX1s3kTqM"
        "9YV+/wCpO0Qss5EhV/E6kz0BNCgtAytf/s0Botvxt3kGCN8ALqcBAAAAAAAAACBOAAAAAEAABQQK"
        "AAQACAADBgIBDDkwAAAAAAAABmludi3DqTQyAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAID2mGi7Qf/G5F+21lcbfEtnpikMqUlm"
        "pUPk8OrngIRNUwvIsKVYXLCw5skVoBPgXp5Sy1fP9dfS4Zh/BGnXgAE="
    ),
    "2022-v0-memo-rpc": (
        "AgAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AAAAAAAAAADzjWkzb6JNMXtptNHpsMkkIqbxZT6P0V1AtVkclnTOiodI6ukBPysbVfYCOmmbN2bE"
        "HkJIYzoKzwaB9dD29D0CgAIBBAjqSmxj4pxSCr71UHsTLsX5lUd2rr6+e5JCHuppFEbSLAOhB7/z"
        "zhC+HXDdGOdLwJln5NYwm6UNXx3chmQSVTG4del5uyLTPvaw3WwNPntqUrMl2tslZNS3Vf5fxa+I"
        "Qbf5igxIekggI7WHCqqNtamK30lxqRVzZP7UzWsMsYLhEQMGRm/lIRcy/+ytunLDm+e8jOW7xfcS"
        "ayxDmzpAAAAABUpTWpkpIQZNJOhxYNo4fHw1td28kruB5B+oQEEFRI0G3fbh7nWP3hhCXbzkbM3a"
        "thr8TYO5DSf+vfko2KGL/DtELLORIVfxOpM9ATQoLQMrX/7NAaLb8bd5BgjfAC6nAwMDAwMDAwMD"
        "AwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMEBAAFAiBOAAAEAAkDAQAAAAAAAAAGBAIHAwEKDDkwAAAA"
        "AAAABgUACGludi3DqTQyAA=="
    ),
    "2022-v1-nonce-rpc": (
        "gQIBAw8AAAADAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwIH6kpsY+KcUgq+9VB7Ey7F"
        "+ZVHdq6+vnuSQh7qaRRG0iwDoQe/884Qvh1w3RjnS8CZZ+TWMJulDV8d3IZkElUxuHXpebsi0z72"
        "sN1sDT57alKzJdrbJWTUt1X+X8WviEG3+YoMSHpIICO1hwqqjbWpit9JcakVc2T+1M1rDLGC4REF"
        "SlNamSkhBk0k6HFg2jh8fDW13bySu4HkH6hAQQVEjQbd9uHudY/eGEJdvORszdq2GvxNg7kNJ/69"
        "+SjYoYv8O0Qss5EhV/E6kz0BNCgtAytf/s0Botvxt3kGCN8ALqcBAAAAAAAAACBOAAAAAEAABQQK"
        "AAQAIAACBgMBDDkwAAAAAAAABjAwMDEwMjAzMDQwNTA2MDcwODA5MGEwYjBjMGQwZTBmAAAAAAAA"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "AMt26tA8A2T1X8K/wWZnMcG5xIPjsTlLp5tkyx2tPuQj87BH/qnJr45ojM+bpfQioli9u79/q81F"
        "cj0kXKyTxgY="
    ),
}


# ============================================================================
# Helpers
# ============================================================================


class Rpc:
    """A mocked cluster that records the RPC methods called."""

    def __init__(self, **overrides):
        self.genesis = GENESIS[SOLANA_DEVNET]
        self.program = TOKEN_PROGRAM_ID
        self.decimals = 6
        self.mint_data = None
        self.hint_valid = True
        self.calls = []
        self.__dict__.update(overrides)

    def handle(self, request):
        body = json.loads(request.content)
        method = body["method"]
        self.calls.append(method)
        if method == "getGenesisHash":
            result = self.genesis
        elif method == "getLatestBlockhash":
            result = _context({"blockhash": BLOCKHASH, "lastValidBlockHeight": 9})
        elif method == "isBlockhashValid":
            result = _context(self.hint_valid)
        else:
            assert method == "getAccountInfo"
            result = _context(self._mint())
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
        )

    def _mint(self):
        data = self.mint_data
        if data is None:
            raw = bytearray(82)
            raw[44], raw[45] = self.decimals, 1
            data = bytes(raw)
        if data == b"":
            return None
        return {
            "lamports": 1,
            "owner": str(self.program),
            "executable": False,
            "rentEpoch": 0,
            "space": len(data),
            "data": [base64.b64encode(data).decode(), "base64"],
        }

    def client(self, **kwargs):
        transport = httpx.MockTransport(self.handle)
        return Client(
            "https://rpc.test", http_client=httpx.Client(transport=transport), **kwargs
        )

    def async_client(self, **kwargs):
        transport = httpx.MockTransport(self.handle)
        return AsyncClient(
            "https://rpc.test",
            http_client=httpx.AsyncClient(transport=transport),
            **kwargs,
        )


def _context(value):
    return {"context": {"slot": 1}, "value": value}


def make_offer(version=2, extra=None, **changes):
    wire = {
        "scheme": "exact",
        "network": SOLANA_DEVNET if version == 2 else "solana-devnet",
        "amount" if version == 2 else "maxAmountRequired": "12345",
        "asset": USDC_DEVNET,
        "payTo": str(PAYEE),
        "maxTimeoutSeconds": 60,
        "extra": {"feePayer": str(FEE_PAYER.public_key), **(extra or {})},
        **changes,
    }
    if version == 1:
        wire = {"resource": URL, "description": "d", "outputSchema": None, **wire}
    return wire


def make_required(*offers, version=2):
    data = {"x402Version": version, "error": "pay up", "accepts": list(offers)}
    if version == 2:
        data["resource"] = {"url": URL, "description": "d", "mimeType": "text/plain"}
        data["extensions"] = {"demo": {"info": {"a": 1}, "schema": {}}}
    return data


def encode(data):
    return base64.b64encode(json.dumps(data).encode()).decode()


def parse(*offers, version=2):
    data = make_required(*offers, version=version)
    if version == 1:
        return parse_payment_required({}, json.dumps(data))
    return parse_payment_required({"payment-required": encode(data)})


def offer_with(version=2, extra=None, **changes):
    return parse(make_offer(version, extra, **changes), version=version).accepts[0]


def pay(offer, rpc=None, max_amount=12345):
    return create_payment((rpc or Rpc()).client(), PAYER, offer, max_amount=max_amount)


def with_transaction(payment, transaction):
    raw = transaction.serialize(require_all_signatures=False)
    return dataclasses.replace(payment, transaction=base64.b64encode(raw).decode())


@pytest.fixture
def signatures(monkeypatch):
    """Record every signature made, to prove that refusals come first."""
    made = []
    original = Keypair.sign

    def sign(self, message):
        made.append(self.public_key)
        return original(self, message)

    monkeypatch.setattr(Keypair, "sign", sign)
    return made


def refuses(reason, function, *args, **kwargs):
    with pytest.raises(X402Error) as caught:
        function(*args, **kwargs)
    assert caught.value.reason == reason, caught.value
    return caught.value


# ============================================================================
# Constants, parsing, selection
# ============================================================================


def test_network_ids_are_genesis_hash_prefixes():
    for network, genesis in GENESIS.items():
        assert network == f"solana:{genesis[:32]}"
    assert USDC_MAINNET == "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert USDC_DEVNET == "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"


@pytest.mark.parametrize("version", [1, 2])
def test_offers_round_trip_unchanged(version):
    wire = make_offer(version, {"name": "USDC"}, unknownField={"kept": [1]})
    required = parse(wire, version=version)
    assert required.accepts[0].to_dict() == wire
    assert required.to_dict() == make_required(wire, version=version)
    assert required.accepts[0].caip2_network == SOLANA_DEVNET


def test_header_wins_over_body_and_response_is_accepted():
    header = encode(make_required(make_offer()))
    response = httpx.Response(
        402, headers={"PAYMENT-REQUIRED": header}, json=make_required(version=1)
    )
    assert parse_payment_required(response).x402_version == 2
    refuses("invalid_payment_required", parse_payment_required, httpx.Response(200))
    refuses("invalid_payment_required", parse_payment_required, httpx.Response(402))


def test_other_chains_are_skipped_even_if_unparsable():
    required = parse({"network": "eip155:8453", "amount": "1.5"}, make_offer())
    assert required.other_networks == ("eip155:8453",)
    assert len(required.accepts) == 1
    only_evm = parse({"network": "eip155:8453"})
    error = refuses("no_acceptable_requirements", select_requirements, only_evm)
    assert "eip155:8453" in str(error)


@pytest.mark.parametrize(
    "header",
    [
        "%%%",
        "",
        base64.b64encode(b"{").decode(),
        base64.b64encode(b"[]").decode(),
        base64.b64encode(b"\xff\xfe").decode(),
        base64.b64encode(b'{"x402Version": NaN}').decode(),
        base64.b64encode(b"[" * 100_000).decode(),
        encode({}),
        encode({"x402Version": 2}),
        encode({"x402Version": 2, "accepts": {}}),
        encode({"x402Version": 2, "accepts": [1]}),
        encode({"x402Version": 1, "accepts": []}),
        encode({"x402Version": "2", "accepts": []}),
        encode({"x402Version": True, "accepts": []}),
        encode({**make_required(), "resource": "text"}),
    ],
)
def test_malformed_headers_are_refused(header):
    with pytest.raises(X402Error):
        parse_payment_required({"PAYMENT-REQUIRED": header})


@pytest.mark.parametrize(
    "field", ["scheme", "network", "amount", "asset", "payTo", "maxTimeoutSeconds"]
)
def test_missing_or_mistyped_offer_fields_are_refused(field):
    wire = make_offer()
    wire[field] = ["x"]
    refuses("malformed_message", parse, wire)
    del wire[field]
    refuses("malformed_message", parse, wire)


@pytest.mark.parametrize(
    "amount", ["", "-1", "+1", "1.0", "1e3", " 1", "01", "0x10", "١", "9" * 5000, "1\n"]
)
def test_non_canonical_amounts_are_refused(amount):
    refuses("malformed_message", parse, make_offer(amount=amount))


def test_v1_body_must_be_v1():
    refuses(
        "invalid_x402_version", parse_payment_required, {}, make_required(version=2)
    )


def test_select_applies_limits_and_defaults_to_usdc():
    other_mint = str(PublicKey(bytes([5]) * 32))
    cheap = make_offer(amount="5", asset=other_mint)
    usdc = make_offer(amount="100")
    required = parse(cheap, usdc)
    assert select_requirements(required).amount == 100
    assert select_requirements(required, asset=other_mint).amount == 5
    assert select_requirements(required, max_amount=100).amount == 100
    refuses("no_acceptable_requirements", select_requirements, required, max_amount=99)
    refuses(
        "no_acceptable_requirements",
        select_requirements,
        required,
        network=SOLANA_MAINNET,
    )
    assert select_requirements(required, network="solana-devnet").amount == 100
    refuses("invalid_network", select_requirements, required, network="eip155:1")


def test_select_prefers_authorization_then_price_and_skips_unsupported():
    required = parse(
        make_offer(amount="1", extra={"paymentFlow": "escrow"}),
        make_offer(amount="2", extra={"paymentFlow": "upfront"}),
        make_offer(amount="4"),
        make_offer(amount="3", extra={"paymentFlow": "authorization"}),
    )
    assert select_requirements(required).amount == 3


def test_select_refuses_to_guess_the_cluster():
    required = parse(
        make_offer(), make_offer(network=SOLANA_MAINNET, asset=USDC_MAINNET)
    )
    refuses("ambiguous_network", select_requirements, required)
    chosen = select_requirements(required, network=SOLANA_MAINNET)
    assert chosen.asset == USDC_MAINNET


# ============================================================================
# Building, compared with the reference implementation
# ============================================================================


def resolved(transaction_base64):
    """Instructions with accounts and privileges, independent of key order."""
    transaction = VersionedTransaction.from_buffer(base64.b64decode(transaction_base64))
    message = transaction.message
    keys = message.static_account_keys
    return (
        message.VERSION,
        message.recent_blockhash,
        getattr(message, "config", None),
        keys[:2],
        [
            (
                keys[item.program_id_index],
                [
                    (
                        keys[index],
                        message.is_account_signer(index),
                        message.is_account_writable(index),
                    )
                    for index in item.accounts
                ],
                bytes(item.data),
            )
            for item in message.instructions
        ],
    )


@pytest.mark.parametrize("name", REFERENCE)
@pytest.mark.parametrize("version", [1, 2])
def test_matches_reference_transactions(name, version, monkeypatch):
    program, tx_version, memo, source = name.split("-")
    extra = {}
    if tx_version == "v1":
        extra["transactionVersions"] = [0, 1]
    if memo == "memo":
        extra["memo"] = "inv-é42"
    if source == "hint":
        extra["recentBlockhash"] = HINTED_BLOCKHASH
    token_program = TOKEN_PROGRAM_ID if program == "spl" else TOKEN_2022_PROGRAM_ID
    offer = offer_with(version, extra)

    # Everything must match except the compute unit limit: the reference's
    # 20,000 is too low for longer memos.
    monkeypatch.setattr(x402, "_compute_unit_limit", lambda memo: 20_000)
    monkeypatch.setattr(x402.os, "urandom", lambda size: NONCE[:size])
    payment = pay(offer, Rpc(program=token_program))
    assert resolved(payment.transaction) == resolved(REFERENCE[name])

    # The reference's own payment passes our verifier.
    theirs = dataclasses.replace(payment, transaction=REFERENCE[name])
    mint_state = (
        TokenMint(None, 0, 6, True, None, token_program)
        if token_program == TOKEN_2022_PROGRAM_ID
        else None
    )
    verified = verify_payment_transaction(theirs, offer, mint=mint_state)
    assert verified.payer == PAYER.public_key
    assert verified.token_program_id == token_program


@pytest.mark.parametrize("raw_responses", [False, True])
@pytest.mark.parametrize("version", [1, 2])
def test_payment_header_round_trip_sync_and_async(version, raw_responses):
    offer = offer_with(version)
    clean = not raw_responses
    payment = create_payment(
        Rpc().client(clean_response=clean), PAYER, offer, max_amount=12345
    )
    other = asyncio.run(
        create_payment_async(
            Rpc().async_client(clean_response=clean), PAYER, offer, max_amount=12345
        )
    )
    # Only the random memo differs.
    assert resolved(payment.transaction)[4][:3] == resolved(other.transaction)[4][:3]
    assert payment.transaction != other.transaction

    wire = json.loads(base64.b64decode(payment.header_value))
    if version == 2:
        assert payment.header_name == "PAYMENT-SIGNATURE"
        required = make_required()
        assert wire == {
            "x402Version": 2,
            "resource": required["resource"],
            "accepted": make_offer(),
            "payload": {"transaction": payment.transaction},
            "extensions": required["extensions"],
        }
    else:
        assert payment.header_name == "X-PAYMENT"
        assert wire == {
            "x402Version": 1,
            "scheme": "exact",
            "network": "solana-devnet",
            "payload": {"transaction": payment.transaction},
        }
    parsed = PaymentPayload.from_headers(
        {payment.header_name.lower(): payment.header_value}
    )
    assert parsed.to_dict() == wire
    verified = verify_payment_transaction(parsed, offer)
    assert verified.amount == 12345
    assert verified.destination == get_associated_token_address(PAYEE, USDC_DEVNET)
    assert verified.source == get_associated_token_address(
        PAYER.public_key, USDC_DEVNET
    )


def test_only_the_payer_signs(signatures):
    payment = pay(offer_with())
    assert signatures == [PAYER.public_key]
    transaction = VersionedTransaction.from_buffer(
        base64.b64decode(payment.transaction)
    )
    assert transaction.signatures[0] == bytes(64)
    assert transaction.message.static_account_keys[0] == FEE_PAYER.public_key


def test_decimals_and_token_program_come_from_the_chain():
    rpc = Rpc(program=TOKEN_2022_PROGRAM_ID, decimals=9)
    offer = offer_with()
    payment = pay(offer, rpc)
    instruction = resolved(payment.transaction)[4][2]
    assert instruction[0] == TOKEN_2022_PROGRAM_ID
    assert instruction[2][9] == 9


def test_foreign_blockhash_hint_is_not_signed():
    # A server naming devnet could hint a mainnet blockhash to replay there.
    offer = offer_with(extra={"recentBlockhash": HINTED_BLOCKHASH})
    rpc = Rpc(hint_valid=False)
    assert resolved(pay(offer, rpc).transaction)[1] == BLOCKHASH
    assert "isBlockhashValid" in rpc.calls
    assert resolved(pay(offer).transaction)[1] == HINTED_BLOCKHASH
    malformed = offer_with(extra={"recentBlockhash": "nope"})
    assert resolved(pay(malformed).transaction)[1] == BLOCKHASH


# ============================================================================
# Refusals before signing
# ============================================================================

FEE = str(FEE_PAYER.public_key)
SPLIT = {"payTo": str(PublicKey(bytes([6]) * 32)), "amount": "5"}
BAD = "invalid_payment_requirements"
MISSING_FEE_PAYER = "invalid_exact_svm_payload_missing_fee_payer"
BAD_VERSION = "unsupported_transaction_version"


@pytest.mark.parametrize(
    ("reason", "changes"),
    [
        ("amount_exceeds_maximum", {"amount": "12346"}),
        (BAD, {"amount": "0"}),
        (BAD, {"amount": str(2**64)}),
        ("unsupported_scheme", {"scheme": "upto"}),
        ("invalid_network", {"network": "solana:short"}),
        ("invalid_network", {"network": "solana-devnet"}),
        ("invalid_network", {"network": SOLANA_MAINNET}),
        (BAD, {"asset": "USDC"}),
        (BAD, {"payTo": "merchant"}),
        (BAD, {"payTo": str(PAYER.public_key)}),
        (MISSING_FEE_PAYER, {"extra": None}),
        (MISSING_FEE_PAYER, {"extra": {}}),
        (MISSING_FEE_PAYER, {"extra": {"feePayer": 5}}),
        (BAD, {"extra": {"feePayer": "x"}}),
        (BAD, {"extra": {"feePayer": str(PAYER.public_key)}}),
        ("unsupported_extra", {"extra": {"feePayer": FEE, "surcharge": "1"}}),
        ("unsupported_extra", {"extra": {"feePayer": FEE, "splits": [SPLIT]}}),
        ("unsupported_extra", {"extra": {"feePayer": FEE, "splits": {}}}),
        (
            "unsupported_extra",
            {"extra": {"feePayer": FEE, "ataCreationRequired": True}},
        ),
        ("unsupported_extra", {"extra": {"feePayer": FEE, "paymentFlow": "escrow"}}),
        (
            "unsupported_extra",
            {"extra": {"feePayer": FEE, "assetTransferMethod": "channel"}},
        ),
        (BAD, {"extra": {"feePayer": FEE, "memo": 1}}),
        (BAD, {"extra": {"feePayer": FEE, "memo": "é" * 129}}),
        (BAD, {"extra": {"feePayer": FEE, "memo": "\ud800"}}),
        (BAD, {"extra": {"feePayer": FEE, "decimals": 9}}),
        (BAD, {"extra": {"feePayer": FEE, "decimals": "6"}}),
        (BAD_VERSION, {"extra": {"feePayer": FEE, "transactionVersions": []}}),
        (BAD_VERSION, {"extra": {"feePayer": FEE, "transactionVersions": ["1"]}}),
        (BAD_VERSION, {"extra": {"feePayer": FEE, "transactionVersions": [0, 2]}}),
        (BAD_VERSION, {"extra": {"feePayer": FEE, "transactionVersions": [True]}}),
        (BAD_VERSION, {"extra": {"feePayer": FEE, "transactionVersions": None}}),
    ],
)
def test_refusals_never_sign(reason, changes, signatures):
    offer = offer_with(**{key: val for key, val in changes.items() if key != "extra"})
    if "extra" in changes:
        offer = dataclasses.replace(offer, extra=changes["extra"])
    refuses(reason, pay, offer)

    async def run():
        await create_payment_async(Rpc().async_client(), PAYER, offer, max_amount=12345)

    refuses(reason, asyncio.run, run())
    assert signatures == []


def test_harmless_extra_fields_are_accepted():
    extra = {
        "splits": [],
        "ataCreationRequired": False,
        "assetTransferMethod": "default",
        "paymentFlow": "upfront",
        "decimals": 6,
        "name": "USDC",
        "lastValidBlockHeight": "9",
        "memo": "",
    }
    offer = offer_with(extra=extra)
    verify_payment_transaction(pay(offer), offer)


@pytest.mark.parametrize(
    "rpc",
    [
        Rpc(mint_data=b""),
        Rpc(mint_data=bytes(82)),
        Rpc(mint_data=bytes(165)),
        Rpc(program=PublicKey(bytes([8]) * 32)),
        # Token-2022 transfer hook (type 14) and transfer fee (type 1).
        Rpc(
            program=TOKEN_2022_PROGRAM_ID,
            mint_data=bytes(45)
            + b"\x01"
            + bytes(119)
            + b"\x01\x0e\x00\x40\x00"
            + bytes(64),
        ),
        Rpc(
            program=TOKEN_2022_PROGRAM_ID,
            mint_data=bytes(45)
            + b"\x01"
            + bytes(119)
            + b"\x01\x01\x00\x6c\x00"
            + bytes(108),
        ),
    ],
    ids=["missing", "uninitialized", "token-account", "program", "hook", "fee"],
)
def test_unusable_mints_never_sign(rpc, signatures, request):
    error = refuses("unsupported_asset", pay, offer_with(), rpc)
    name = request.node.callspec.id
    if name in ("hook", "fee"):
        assert f"transfer-{name}" in str(error)
    assert signatures == []


@pytest.mark.parametrize("genesis", [None, "", "0" * 44, GENESIS[SOLANA_TESTNET]])
def test_wrong_cluster_never_signs(genesis, signatures):
    refuses("invalid_network", pay, offer_with(), Rpc(genesis=genesis))
    assert signatures == []


def test_fee_payer_inside_the_transfer_never_signs(signatures):
    for owner in (PAYEE, PAYER.public_key):
        account = get_associated_token_address(owner, USDC_DEVNET)
        refuses(
            "invalid_exact_svm_payload_transaction_fee_payer_transferring_funds",
            pay,
            offer_with(extra={"feePayer": str(account)}),
        )
    assert signatures == []


def test_max_amount_is_mandatory_and_strict(signatures):
    offer = offer_with()
    client = Rpc().client()
    with pytest.raises(TypeError):
        create_payment(client, PAYER, offer)
    for value in (True, 1.5, "12345", None):
        with pytest.raises(TypeError):
            create_payment(client, PAYER, offer, max_amount=value)
    with pytest.raises(ValueError):
        create_payment(client, PAYER, offer, max_amount=-1)
    refuses("amount_exceeds_maximum", pay, offer, max_amount=12344)
    assert signatures == []


def test_rpc_errors_propagate_without_signing(signatures):
    def fail(request):
        error = {"code": -32000, "message": "down"}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": error})

    http = httpx.Client(transport=httpx.MockTransport(fail))
    client = Client("https://rpc.test", http_client=http)
    with pytest.raises(RPCRequestError):
        create_payment(client, PAYER, offer_with(), max_amount=12345)
    assert signatures == []


# ============================================================================
# Verifying
# ============================================================================


def instructions(**changes):
    source = get_associated_token_address(PAYER.public_key, USDC_DEVNET)
    target = get_associated_token_address(PAYEE, USDC_DEVNET)
    arguments = {
        "source": source,
        "mint": USDC_DEVNET,
        "destination": target,
        "authority": PAYER.public_key,
        "amount": 12345,
        "decimals": 6,
        **changes,
    }
    return [
        set_compute_unit_limit(40_000),
        set_compute_unit_price(1),
        transfer_checked(**arguments),
        create_memo("nonce"),
    ]


def check(items, extra=None, fee_payer=None, signers=(PAYER,), config=None):
    payer = fee_payer or FEE_PAYER.public_key
    if config is None:
        message = MessageV0.compile(payer, items, BLOCKHASH)
    else:
        message = MessageV1.compile(payer, items, BLOCKHASH, config)
    transaction = VersionedTransaction(message, list(signers))
    transaction.sign()
    offer = offer_with(extra=extra)
    payment = PaymentPayload(2, "exact", SOLANA_DEVNET, "", accepted=offer)
    return verify_payment_transaction(with_transaction(payment, transaction), offer)


SVM = "invalid_exact_svm_payload_"
ORDER = SVM + "transaction_instructions_order"
LIGHTHOUSE = PublicKey("L2TExMFKdjpN9kozasaurPirfHy9P8sbXoAN1qA3S95")
STRANGER = Keypair.from_seed(bytes([11]) * 32)


def test_verify_accepts_wallet_assertions_and_extra_memos():
    limit, price, pay_ix, memo = instructions()
    guard = Instruction([AccountMeta(PAYEE, False, False)], LIGHTHOUSE, b"\x02")
    assert check([guard, limit, guard, price, pay_ix, memo, memo, guard])
    assert check([limit, price, pay_ix])


def test_verify_refuses_other_layouts():
    limit, price, pay_ix, memo = instructions()
    fee_payer = FEE_PAYER.public_key
    guard = Instruction([], LIGHTHOUSE, b"\x00")
    payer_meta = AccountMeta(PAYER.public_key, True, False)
    signed_guard = Instruction([payer_meta], LIGHTHOUSE, b"\x02")
    cases = [
        (ORDER, [price, limit, pay_ix]),
        (ORDER, [limit, limit, price, pay_ix]),
        (ORDER, [limit, pay_ix, price]),
        (ORDER, [limit, pay_ix]),
        (ORDER, [pay_ix]),
        (ORDER, [limit, price, pay_ix, pay_ix]),
        (ORDER, [limit, price, memo, pay_ix]),
        (ORDER, [limit, price, pay_ix, set_compute_unit_limit(1)]),
        (SVM + "no_transfer_instruction", [limit, price, signed_guard]),
        (SVM + "invalid_lighthouse_instruction", [guard, limit, price, pay_ix]),
        (
            SVM + "unknown_instruction",
            [limit, price, pay_ix, transfer(PAYER.public_key, PAYEE, 1)],
        ),
        (
            SVM + "transaction_fee_payer_transferring_funds",
            [limit, price, pay_ix, transfer(fee_payer, PAYEE, 1)],
        ),
        (
            SVM + "transaction_fee_payer_transferring_funds",
            [limit, price, pay_ix, create_memo("x", [fee_payer])],
        ),
        (
            SVM + "transaction_instructions_compute_limit_instruction_too_high",
            [set_compute_unit_limit(400_001), price, pay_ix],
        ),
        (
            SVM + "transaction_instructions_compute_price_instruction_too_high",
            [limit, set_compute_unit_price(5_000_001), pay_ix],
        ),
    ]
    for reason, items in cases:
        refuses(reason, check, items)
    assert check([limit, set_compute_unit_price(5_000_000), pay_ix])


@pytest.mark.parametrize(
    ("reason", "changes"),
    [
        ("amount_mismatch", {"amount": 12344}),
        ("amount_mismatch", {"amount": 12346}),
        ("mint_mismatch", {"mint": USDC_MAINNET}),
        ("recipient_mismatch", {"destination": PAYEE}),
        ("recipient_mismatch", {"token_program_id": TOKEN_2022_PROGRAM_ID}),
        (
            "recipient_mismatch",
            {"source": get_associated_token_address(PAYEE, USDC_DEVNET)},
        ),
    ],
)
def test_verify_refuses_other_transfers(reason, changes):
    refuses(SVM + reason, check, instructions(**changes))


def test_verify_checks_memo_signers_and_fee_payer():
    limit, price, pay_ix, memo = instructions()
    assert check([limit, price, pay_ix, memo], {"memo": "nonce"})
    refuses(
        SVM + "memo_mismatch", check, [limit, price, pay_ix, memo], {"memo": "other"}
    )
    refuses(SVM + "memo_count", check, [limit, price, pay_ix], {"memo": "nonce"})
    refuses("invalid_payload", check, instructions(), fee_payer=STRANGER.public_key)
    extra_signer = create_memo("x", [STRANGER.public_key])
    refuses(
        "invalid_payload",
        check,
        [limit, price, pay_ix, extra_signer],
        signers=[PAYER, STRANGER],
    )
    refuses(SVM + "signature", check, instructions(), signers=[])


def test_verify_version_1_budget():
    items = instructions()[2:]
    extra = {"transactionVersions": [1]}

    def config(**changes):
        values = {
            "priority_fee": 1,
            "compute_unit_limit": 40_000,
            "loaded_accounts_data_size_limit": 4_194_304,
            **changes,
        }
        return TransactionConfig(**values)

    assert check(items, extra, config=config())
    # 5 lamports per compute unit is the cap.
    assert check(items, extra, config=config(priority_fee=200_000))
    price = SVM + "transaction_instructions_compute_price_instruction_too_high"
    refuses(price, check, items, extra, config=config(priority_fee=200_001))
    refuses(price, check, items, extra, config=config(priority_fee=2**64 - 1))
    limit = SVM + "transaction_instructions_compute_limit_instruction_too_high"
    refuses(limit, check, items, extra, config=config(compute_unit_limit=400_001))
    heap = SVM + "transaction_v1_heap_size"
    refuses(heap, check, items, extra, config=config(heap_size=65_536))
    refuses(BAD_VERSION, check, items, config=config())
    refuses(BAD_VERSION, check, instructions(), extra)


def test_verify_refuses_corrupted_payloads():
    offer = offer_with()
    payment = pay(offer)
    undecodable = SVM + "transaction_could_not_be_decoded"
    raw = base64.b64decode(payment.transaction)
    for value in ("", "%%%", "AgAA", payment.transaction[:-8]):
        broken = dataclasses.replace(payment, transaction=value)
        refuses(undecodable, verify_payment_transaction, broken, offer)
    # Flip one bit of the payer's signature, then of the memo.
    for index in (1 + 64 + 5, len(raw) - 5):
        changed = bytearray(raw)
        changed[index] ^= 1
        broken = dataclasses.replace(
            payment, transaction=base64.b64encode(changed).decode()
        )
        refuses(SVM + "signature", verify_payment_transaction, broken, offer)
    # Dropping the version byte makes it a legacy transaction.
    legacy = base64.b64encode(raw[:129] + raw[130:-1]).decode()
    broken = dataclasses.replace(payment, transaction=legacy)
    refuses(BAD_VERSION, verify_payment_transaction, broken, offer)


def test_verify_uses_the_servers_offer():
    payment = pay(offer_with())
    dearer = offer_with(amount="99999")
    refuses("invalid_payload", verify_payment_transaction, payment, dearer)
    lying = dataclasses.replace(payment, accepted=dearer)
    refuses(SVM + "amount_mismatch", verify_payment_transaction, lying, dearer)
    v1 = pay(offer_with(1))
    refuses("invalid_x402_version", verify_payment_transaction, v1, offer_with())


def test_payment_headers_are_validated():
    good = pay(offer_with())
    refuses("invalid_payload", PaymentPayload.from_headers, {})
    both = {"PAYMENT-SIGNATURE": good.header_value, "X-PAYMENT": good.header_value}
    refuses("invalid_payload", PaymentPayload.from_headers, both)
    wrong = {"X-PAYMENT": good.header_value}
    refuses("invalid_x402_version", PaymentPayload.from_headers, wrong)
    for data in ({"x402Version": 2}, {"x402Version": 2, "payload": {}}):
        refuses(
            "malformed_message",
            PaymentPayload.from_headers,
            {"PAYMENT-SIGNATURE": encode(data)},
        )


# ============================================================================
# The full HTTP flow
# ============================================================================


class Server:
    """A resource server and facilitator in one, verifying each payment."""

    def __init__(self, version=2, always_402=False, fail_paid=False, **offer):
        self.required = build_payment_required(
            **{
                "url": URL,
                "amount": 10_000,
                "pay_to": PAYEE,
                "fee_payer": FEE_PAYER.public_key,
                "network": SOLANA_DEVNET,
                "x402_version": version,
                **offer,
            }
        )
        self.version = version
        self.always_402 = always_402
        self.fail_paid = fail_paid
        self.requests = []
        self.payments = []

    def handle(self, request):
        self.requests.append(request)
        names = ("PAYMENT-SIGNATURE", "X-PAYMENT")
        paid = any(name in request.headers for name in names)
        if paid:
            payment = PaymentPayload.from_headers(request.headers)
            self.payments.append(
                verify_payment_transaction(payment, self.required.accepts[0])
            )
            if self.fail_paid:
                raise httpx.ReadTimeout("slow", request=request)
        if not paid or self.always_402:
            return httpx.Response(
                402, headers=self.required.headers, json=self.required.body
            )
        receipt = SettlementResponse(
            True,
            str(Signature(bytes([1] * 64))),
            self.required.accepts[0].network,
            payer=str(PAYER.public_key),
        )
        prefix = "X-" if self.version == 1 else ""
        return httpx.Response(
            200,
            headers={f"{prefix}PAYMENT-RESPONSE": receipt.header_value},
            json={"echo": request.content.decode()},
        )

    def fetch(self, *, rpc=None, max_amount=10_000, method="POST", url=URL, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(self.handle)) as http:
            return pay_and_fetch(
                http,
                method,
                url,
                client=(rpc or Rpc()).client(),
                payer=PAYER,
                max_amount=max_amount,
                **kwargs,
            )

    def fetch_async(self, *, max_amount=10_000, url=URL, **kwargs):
        async def run():
            transport = httpx.MockTransport(self.handle)
            async with httpx.AsyncClient(transport=transport) as http:
                return await pay_and_fetch_async(
                    http,
                    "POST",
                    url,
                    client=Rpc().async_client(),
                    payer=PAYER,
                    max_amount=max_amount,
                    **kwargs,
                )

        return asyncio.run(run())


@pytest.mark.parametrize("mode", ["fetch", "fetch_async"])
@pytest.mark.parametrize("version", [1, 2])
def test_pay_and_fetch(version, mode):
    server = Server(version)
    response = getattr(server, mode)(
        json={"q": 1}, headers={"X-Test": "yes"}, params={"a": "b"}
    )
    assert response.status_code == 200
    assert json.loads(response.json()["echo"]) == {"q": 1}
    receipt = decode_payment_response(response)
    assert receipt.success and receipt.payer == str(PAYER.public_key)
    first, second = server.requests
    assert first.url == second.url and first.content == second.content
    assert second.headers["X-Test"] == "yes"
    assert [item.amount for item in server.payments] == [10_000]


def test_streamed_bodies_are_replayed():
    server = Server()
    response = server.fetch(content=(part for part in (b"ab", b"cd")))
    assert response.json() == {"echo": "abcd"}
    assert server.requests[1].headers["content-length"] == "4"
    assert "transfer-encoding" not in server.requests[1].headers


@pytest.mark.parametrize("mode", ["fetch", "fetch_async"])
def test_never_pays_twice(mode, signatures):
    server = Server(always_402=True)
    response = getattr(server, mode)()
    assert response.status_code == 402
    assert len(server.requests) == 2
    assert signatures == [PAYER.public_key]


@pytest.mark.parametrize("mode", ["fetch", "fetch_async"])
def test_lost_paid_response_is_not_retried(mode):
    server = Server(fail_paid=True)
    with pytest.raises(httpx.ReadTimeout) as caught:
        getattr(server, mode)()
    assert "already sent" in caught.value.__notes__[0]
    assert len(server.requests) == 2


@pytest.mark.parametrize("mode", ["fetch", "fetch_async"])
def test_too_expensive_never_signs(mode, signatures):
    server = Server()
    refuses("no_acceptable_requirements", getattr(server, mode), max_amount=9_999)
    assert len(server.requests) == 1
    assert signatures == []


def test_unknown_asset_needs_opt_in(signatures):
    mint = str(PublicKey(bytes([5]) * 32))
    server = Server(asset=mint)
    refuses("no_acceptable_requirements", server.fetch)
    assert signatures == []
    assert server.fetch(asset=mint).status_code == 200


def test_cluster_comes_from_the_rpc_client(signatures):
    mainnet = Rpc(genesis=GENESIS[SOLANA_MAINNET])
    refuses("no_acceptable_requirements", Server().fetch, rpc=mainnet)
    refuses("invalid_network", Server().fetch, rpc=mainnet, network=SOLANA_DEVNET)
    assert signatures == []


def test_unsafe_requests_are_refused_before_sending(signatures):
    server = Server()
    refuses("insecure_url", server.fetch, url="http://api.test/x")
    with pytest.raises(ValueError, match="redirect"):
        server.fetch(follow_redirects=True)
    with pytest.raises(ValueError, match="already has"):
        server.fetch(headers={"payment-signature": "x"})
    with pytest.raises(TypeError):
        server.fetch(max_amount=0.01)
    assert server.requests == [] and signatures == []
    assert server.fetch(url="http://127.0.0.1:8000/x").status_code == 200


def test_free_resources_and_plain_402():
    def free(request):
        return httpx.Response(204)

    server = Server()
    server.handle = free
    response = server.fetch()
    assert response.status_code == 204
    refuses("missing_payment_response", decode_payment_response, response)
    server.handle = lambda request: httpx.Response(402, text="Payment Required")
    refuses("malformed_message", server.fetch)


def test_failed_settlement_is_decoded():
    data = {
        "success": False,
        "errorReason": "insufficient_funds",
        "transaction": "",
        "network": SOLANA_DEVNET,
        "amount": "5",
    }
    response = httpx.Response(402, headers={"payment-response": encode(data)})
    receipt = decode_payment_response(response)
    assert not receipt.success and receipt.amount == 5
    assert receipt.error_reason == "insufficient_funds"
    assert receipt.to_dict() == data
    for broken in ({**data, "success": "true"}, {**data, "transaction": None}):
        response = httpx.Response(402, headers={"payment-response": encode(broken)})
        refuses("malformed_message", decode_payment_response, response)


# ============================================================================
# Server side
# ============================================================================


def test_build_payment_required():
    built = build_payment_required(
        url=URL,
        amount=10_000,
        pay_to=PAYEE,
        fee_payer=FEE,
        memo="invoice-1",
        transaction_versions=[0, 1],
    )
    assert built.body == {}
    assert parse_payment_required(built.headers) == built
    offer = built.accepts[0]
    assert (offer.network, offer.asset) == (SOLANA_MAINNET, USDC_MAINNET)
    assert offer.extra["memo"] == "invoice-1"

    old = build_payment_required(
        url=URL, amount=1, pay_to=PAYEE, fee_payer=FEE, x402_version=1
    )
    assert old.headers == {}
    assert parse_payment_required({}, json.dumps(old.body)) == old
    assert old.body["accepts"][0]["maxAmountRequired"] == "1"
    assert old.body["accepts"][0]["network"] == "solana"


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 0},
        {"amount": 1.5},
        {"pay_to": "x"},
        {"fee_payer": "x"},
        {"network": SOLANA_TESTNET},
        {"network": "eip155:1"},
        {"memo": "x" * 257},
        {"transaction_versions": [2]},
        {"x402_version": 3},
    ],
)
def test_build_payment_required_refuses_bad_offers(changes):
    values = {"url": URL, "amount": 1, "pay_to": PAYEE, "fee_payer": FEE, **changes}
    with pytest.raises(X402Error):
        build_payment_required(**values)


@pytest.mark.parametrize("version", [1, 2])
def test_facilitator_clients(version):
    offer = offer_with(version)
    payment = pay(offer)
    seen = []

    valid_sig = str(Signature(bytes([1] * 64)))

    def handle(request):
        path = request.url.path
        if path == "/f/supported":
            return httpx.Response(200, json={"kinds": [], "signers": {}})
        seen.append(json.loads(request.content))
        if path == "/f/verify":
            data = {"isValid": False, "invalidReason": "insufficient_funds"}
            return httpx.Response(400, json=data)
        data = {"success": True, "transaction": valid_sig, "network": offer.network}
        return httpx.Response(200, json=data)

    transport = httpx.MockTransport(handle)
    sync = FacilitatorClient(
        "https://f.test/f/", http_client=httpx.Client(transport=transport)
    )
    with sync:
        assert sync.supported()["kinds"] == []
        verdict = sync.verify(payment, offer)
        assert (verdict.is_valid, verdict.invalid_reason) == (
            False,
            "insufficient_funds",
        )
        assert sync.settle(payment, offer).transaction == valid_sig

    async def run():
        http = httpx.AsyncClient(transport=transport)
        async with AsyncFacilitatorClient("https://f.test/f", http_client=http) as f:
            assert (await f.supported())["kinds"] == []
            assert not (await f.verify(payment, offer)).is_valid
            assert (await f.settle(payment, offer)).success

    asyncio.run(run())
    assert len(seen) == 4
    for body in seen:
        assert body == {
            "x402Version": version,
            "paymentPayload": payment.to_dict(),
            "paymentRequirements": offer.to_dict(),
        }


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="oops"),
        httpx.Response(200, text="oops"),
        httpx.Response(200, json={}),
        httpx.Response(302, headers={"location": "https://evil.test"}),
        # An error status contradicting a positive body.
        httpx.Response(
            500,
            json={"success": True, "isValid": True, "transaction": "", "network": ""},
        ),
    ],
)
def test_facilitator_errors(response):
    transport = httpx.MockTransport(lambda request: response)
    offer = offer_with()
    payment = pay(offer)
    client = FacilitatorClient(
        "https://f.test", http_client=httpx.Client(transport=transport)
    )
    for call in (
        client.supported,
        lambda: client.verify(payment, offer),
        lambda: client.settle(payment, offer),
    ):
        with pytest.raises(X402Error):
            call()
    refuses("insecure_url", FacilitatorClient, "http://f.test")


def test_public_items_are_documented():
    for name in x402.__all__:
        item = getattr(x402, name)
        if isinstance(item, str):
            continue
        assert "Example" in item.__doc__, name
        for attribute, member in vars(item).items() if isinstance(item, type) else ():
            member = getattr(member, "__func__", member)
            if not attribute.startswith("_") and (
                callable(member) or isinstance(member, property)
            ):
                assert "Example" in member.__doc__, f"{name}.{attribute}"


# ============================================================================
# Live: a real settlement on a local validator
# ============================================================================


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="module")
def validator(tmp_path_factory):
    port = _free_port()
    process = subprocess.Popen(
        [
            "solana-test-validator",
            "--reset",
            "--quiet",
            "--ledger",
            str(tmp_path_factory.mktemp("x402") / "ledger"),
            "--rpc-port",
            str(port),
            "--faucet-port",
            str(_free_port()),
            "--gossip-port",
            str(_free_port()),
            "--bind-address",
            "127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with Client(f"http://127.0.0.1:{port}", local=True) as client:
            _wait(client.is_connected, process)
            yield client
    finally:
        process.terminate()
        process.wait(timeout=60)


def _wait(condition, process=None, seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError("solana-test-validator exited early")
        if condition():
            return
        time.sleep(0.5)
    raise TimeoutError("validator did not reach the expected state")


def _send(client, transaction):
    signature = str(client.send_transaction(transaction))
    _wait(lambda: client.get_transaction(signature, commitment="confirmed"))
    return signature


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("SOLATHON_RUN_LIVE_TESTS") != "1"
    or shutil.which("solana-test-validator") is None,
    reason="Set SOLATHON_RUN_LIVE_TESTS=1 with solana-test-validator installed",
)
@pytest.mark.parametrize("memo", [None, "m" * 256], ids=["nonce", "long-memo"])
@pytest.mark.parametrize(
    "program", [TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID], ids=["spl", "2022"]
)
def test_live_payment_settles(validator, program, memo):
    client = validator
    payer, facilitator, merchant, mint = (Keypair() for _ in range(4))
    for account in (payer, facilitator):
        client.request_airdrop(account.public_key, 10**9)
        _wait(lambda key=account.public_key: client.get_balance(key) == 10**9)
    source, target = (
        get_associated_token_address(owner.public_key, mint.public_key, program)
        for owner in (payer, merchant)
    )
    rent = client.get_minimum_balance_for_rent_exemption(82)
    setup = [
        create_account(payer.public_key, mint.public_key, rent, 82, program),
        initialize_mint2(
            mint.public_key, 6, payer.public_key, token_program_id=program
        ),
        *(
            create_associated_token_account(
                payer.public_key,
                owner.public_key,
                mint.public_key,
                token_program_id=program,
            )
            for owner in (payer, merchant)
        ),
        mint_to_checked(
            mint.public_key,
            source,
            payer.public_key,
            50_000,
            6,
            token_program_id=program,
        ),
    ]
    blockhash = client.get_latest_blockhash().blockhash
    message = MessageV0.compile(payer.public_key, setup, blockhash)
    _send(client, VersionedTransaction(message, [payer, mint]))
    _wait(lambda: client.get_token_mint(mint.public_key) is not None)
    mint_state = client.get_token_mint(mint.public_key)
    lamports = client.get_balance(payer.public_key)

    network = f"solana:{client.get_genesis_hash()[:32]}"
    required = build_payment_required(
        url=URL,
        amount=12_345,
        pay_to=merchant.public_key,
        fee_payer=facilitator.public_key,
        network=network,
        asset=mint.public_key,
        memo=memo,
    )

    def serve(request):
        if "PAYMENT-SIGNATURE" not in request.headers:
            return httpx.Response(402, headers=required.headers, json=required.body)
        payment = PaymentPayload.from_headers(request.headers)
        verified = verify_payment_transaction(
            payment,
            required.accepts[0],
            mint=mint_state if program == TOKEN_2022_PROGRAM_ID else None,
        )
        verified.transaction.signers = [facilitator]
        signature = _send(client, verified.transaction)
        receipt = SettlementResponse(True, signature, network, str(verified.payer))
        headers = {"PAYMENT-RESPONSE": receipt.header_value}
        return httpx.Response(200, headers=headers, text="sunny")

    with httpx.Client(transport=httpx.MockTransport(serve)) as http:
        response = pay_and_fetch(
            http,
            "GET",
            URL,
            client=client,
            payer=payer,
            max_amount=12_345,
            asset=mint.public_key,
        )
    assert response.text == "sunny"
    assert decode_payment_response(response).success

    def amount(account):
        return client.get_token_account(account, commitment="confirmed").amount

    assert (amount(source), amount(target)) == (50_000 - 12_345, 12_345)
    assert client.get_balance(payer.public_key, commitment="confirmed") == lamports
    spent = 10**9 - client.get_balance(facilitator.public_key, commitment="confirmed")
    assert 10_000 <= spent <= 10_001  # two signatures plus the priority fee


# ============================================================================
# Regression tests for M1 findings (#1, #7, #8, #16, #17)
# ============================================================================


def _valid_sig(fill: int = 1) -> str:
    return str(Signature(bytes([fill] * 64)))


def test_verify_token_2022_requires_mint_and_rejects_extensions_and_mismatches():
    program = TOKEN_2022_PROGRAM_ID
    source = get_associated_token_address(PAYER.public_key, USDC_DEVNET, program)
    target = get_associated_token_address(PAYEE, USDC_DEVNET, program)
    items = instructions(token_program_id=program, source=source, destination=target)

    # Without mint=, Token-2022 verification must refuse.
    refuses("unsupported_asset", check, items)

    # Clean Token-2022 mint succeeds.
    clean_mint = TokenMint(None, 0, 6, True, None, program)
    message = MessageV0.compile(FEE_PAYER.public_key, items, BLOCKHASH)
    tx = VersionedTransaction(message, [PAYER])
    tx.sign()
    offer = offer_with()
    payment = with_transaction(
        PaymentPayload(2, "exact", SOLANA_DEVNET, "", accepted=offer), tx
    )
    verified = verify_payment_transaction(payment, offer, mint=clean_mint)
    assert verified.token_program_id == program

    # SPL Token also validates mint= when supplied.
    spl_items = instructions()
    spl_tx = VersionedTransaction(
        MessageV0.compile(FEE_PAYER.public_key, spl_items, BLOCKHASH), [PAYER]
    )
    spl_tx.sign()
    spl_payment = with_transaction(
        PaymentPayload(2, "exact", SOLANA_DEVNET, "", accepted=offer), spl_tx
    )
    assert (
        verify_payment_transaction(
            spl_payment, offer, mint=TokenMint(None, 0, 6, True, None, TOKEN_PROGRAM_ID)
        ).token_program_id
        == TOKEN_PROGRAM_ID
    )
    refuses(
        SVM + "decimals_mismatch",
        verify_payment_transaction,
        spl_payment,
        offer,
        mint=TokenMint(None, 0, 9, True, None, TOKEN_PROGRAM_ID),
    )

    # Token-2022 mints with transfer-fee, transfer-hook, non-transferable, or unknown extension fail.
    mint_prefix = bytes(44) + b"\x06\x01" + bytes(119)
    fee_mint = parse_mint(
        mint_prefix + b"\x01\x01\x00\x6c\x00" + bytes(108),
        program,
    )
    hook_mint = parse_mint(
        mint_prefix + b"\x01\x0e\x00\x40\x00" + bytes(64),
        program,
    )
    non_transferable_mint = parse_mint(
        mint_prefix + b"\x01\x09\x00\x00\x00",
        program,
    )
    unknown_ext_mint = parse_mint(
        mint_prefix + b"\x01\x63\x00\x00\x00",
        program,
    )
    for bad_mint in (fee_mint, hook_mint, non_transferable_mint, unknown_ext_mint):
        refuses(
            "unsupported_asset",
            verify_payment_transaction,
            payment,
            offer,
            mint=bad_mint,
        )

    # Uninitialized mint, wrong program_id, wrong decimals, wrong type.
    uninit = TokenMint(None, 0, 6, False, None, program)
    refuses(
        "unsupported_asset", verify_payment_transaction, payment, offer, mint=uninit
    )

    wrong_prog = TokenMint(None, 0, 6, True, None, TOKEN_PROGRAM_ID)
    refuses(
        SVM + "mint_mismatch",
        verify_payment_transaction,
        payment,
        offer,
        mint=wrong_prog,
    )

    wrong_dec = TokenMint(None, 0, 9, True, None, program)
    refuses(
        SVM + "decimals_mismatch",
        verify_payment_transaction,
        payment,
        offer,
        mint=wrong_dec,
    )
    offer_with_dec = offer_with(extra={"decimals": 6})
    payment_with_dec = dataclasses.replace(payment, accepted=offer_with_dec)
    refuses(
        "invalid_payment_requirements",
        verify_payment_transaction,
        payment_with_dec,
        offer_with_dec,
        mint=wrong_dec,
    )

    with pytest.raises(TypeError):
        verify_payment_transaction(payment, offer, mint="not-a-mint")


def test_verify_refuses_non_writable_accounts_and_bad_decimals():
    # Non-writable source or destination in MessageV0 and MessageV1.
    for config in (
        None,
        TransactionConfig(
            priority_fee=1,
            compute_unit_limit=40_000,
            loaded_accounts_data_size_limit=4_194_304,
        ),
    ):
        for readonly_index in (0, 2):
            items = instructions()
            if config is not None:
                items = items[2:]
            pay_ix = items[-2] if config is None else items[0]
            new_keys = [
                AccountMeta(
                    m.public_key,
                    m.is_signer,
                    False if idx == readonly_index else m.is_writable,
                )
                for idx, m in enumerate(pay_ix.keys)
            ]
            mutated = Instruction(new_keys, pay_ix.program_id, pay_ix.data)
            if config is None:
                items[2] = mutated
                extra = None
            else:
                items[0] = mutated
                extra = {"transactionVersions": [1]}
            refuses("invalid_payload", check, items, extra=extra, config=config)

    # Decimals mismatch against extra.decimals.
    refuses(
        SVM + "decimals_mismatch",
        check,
        instructions(decimals=3),
        {"decimals": 6},
    )

    # Out-of-range extra.decimals.
    for bad_dec in (-1, 256):
        refuses(
            "invalid_payment_requirements", pay, offer_with(extra={"decimals": bad_dec})
        )


def test_facilitator_settle_validates_receipt_against_requirements():
    offer = offer_with()
    payment = pay(offer)
    good_sig = _valid_sig()

    bad_payloads = [
        (
            "malformed_message",
            {"success": True, "transaction": "", "network": SOLANA_DEVNET},
        ),
        (
            "malformed_message",
            {"success": True, "transaction": "not-a-sig", "network": SOLANA_DEVNET},
        ),
        (
            "malformed_message",
            {
                "success": True,
                "transaction": str(Signature.default()),
                "network": SOLANA_DEVNET,
            },
        ),
        (
            "network_mismatch",
            {"success": True, "transaction": good_sig, "network": SOLANA_MAINNET},
        ),
        (
            "invalid_network",
            {"success": True, "transaction": good_sig, "network": "eip155:1"},
        ),
        (
            "invalid_payload",
            {
                "success": True,
                "transaction": good_sig,
                "network": SOLANA_DEVNET,
                "amount": "1",
            },
        ),
        (
            "malformed_message",
            {"success": False, "transaction": "bad", "network": SOLANA_DEVNET},
        ),
    ]
    for reason, body in bad_payloads:
        transport = httpx.MockTransport(lambda req, b=body: httpx.Response(200, json=b))
        client = FacilitatorClient(
            "https://f.test", http_client=httpx.Client(transport=transport)
        )
        refuses(reason, client.settle, payment, offer)

        async def run_async(t=transport):
            async_client = AsyncFacilitatorClient(
                "https://f.test", http_client=httpx.AsyncClient(transport=t)
            )
            async with async_client:
                return await async_client.settle(payment, offer)

        refuses(reason, asyncio.run, run_async())

    # decode_payment_response also validates transaction & network on success=True.
    refuses(
        "malformed_message",
        decode_payment_response,
        httpx.Response(
            200,
            headers={
                "PAYMENT-RESPONSE": encode(
                    {"success": True, "transaction": "", "network": SOLANA_DEVNET}
                )
            },
        ),
    )

    # Equivalent v1/CAIP-2 network name and matching amount succeed.
    equiv_body = {
        "success": True,
        "transaction": good_sig,
        "network": "solana-devnet",
        "amount": "12345",
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=equiv_body))
    client = FacilitatorClient(
        "https://f.test", http_client=httpx.Client(transport=transport)
    )
    receipt = client.settle(payment, offer)
    assert (
        receipt.success and receipt.transaction == good_sig and receipt.amount == 12345
    )


def test_duplicate_json_keys_refused(signatures):
    raw_offer = (
        '{"x402Version":2,"accepts":[{"scheme":"exact","network":"'
        + SOLANA_DEVNET
        + '","amount":"12345","asset":"'
        + USDC_DEVNET
        + '","payTo":"'
        + str(PAYEE)
        + '","payTo":"'
        + str(STRANGER.public_key)
        + '","maxTimeoutSeconds":60,"extra":{"feePayer":"'
        + FEE
        + '"}}]}'
    )
    header = base64.b64encode(raw_offer.encode()).decode()
    refuses("malformed_message", parse_payment_required, {"PAYMENT-REQUIRED": header})

    raw_nested_dup = (
        '{"x402Version":2,"accepts":[{"scheme":"exact","network":"'
        + SOLANA_DEVNET
        + '","amount":"12345","asset":"'
        + USDC_DEVNET
        + '","payTo":"'
        + str(PAYEE)
        + '","maxTimeoutSeconds":60,"extra":{"feePayer":"'
        + FEE
        + '","name":"A","name":"B"}}]}'
    )
    header2 = base64.b64encode(raw_nested_dup.encode()).decode()
    refuses("malformed_message", parse_payment_required, {"PAYMENT-REQUIRED": header2})

    dup_payload = base64.b64encode(
        b'{"x402Version":2,"payload":{"transaction":"x"},"payload":{"transaction":"y"}}'
    ).decode()
    refuses(
        "malformed_message",
        PaymentPayload.from_headers,
        {"PAYMENT-SIGNATURE": dup_payload},
    )

    dup_receipt = base64.b64encode(
        (
            '{"success":true,"transaction":"'
            + _valid_sig()
            + '","network":"'
            + SOLANA_DEVNET
            + '","network":"'
            + SOLANA_MAINNET
            + '"}'
        ).encode()
    ).decode()
    refuses(
        "malformed_message",
        decode_payment_response,
        httpx.Response(200, headers={"PAYMENT-RESPONSE": dup_receipt}),
    )
    assert signatures == []


def test_non_finite_floats_and_oversized_wire_payloads_refused_before_signing(
    signatures,
):
    # Overflowing float in raw JSON 402 header.
    raw_inf = (
        '{"x402Version":2,"accepts":[{"scheme":"exact","network":"'
        + SOLANA_DEVNET
        + '","amount":"12345","asset":"'
        + USDC_DEVNET
        + '","payTo":"'
        + str(PAYEE)
        + '","maxTimeoutSeconds":60,"extra":{"feePayer":"'
        + FEE
        + '","version":1e400}}]}'
    )
    refuses(
        "malformed_message",
        parse_payment_required,
        {"PAYMENT-REQUIRED": base64.b64encode(raw_inf.encode()).decode()},
    )

    # Manually constructed PaymentRequirements with float("inf") fails before signing.
    inf_offer = dataclasses.replace(
        offer_with(), extra={"feePayer": FEE, "version": float("inf")}
    )
    refuses("invalid_payment_requirements", pay, inf_offer)
    refuses(
        "invalid_payment_requirements",
        asyncio.run,
        create_payment_async(Rpc().async_client(), PAYER, inf_offer, max_amount=12345),
    )
    assert signatures == []

    # Oversized echoed metadata fails before signing.
    big_offer = dataclasses.replace(offer_with(), extensions={"big": "x" * (64 * 1024)})
    refuses("invalid_payment_requirements", pay, big_offer)
    refuses(
        "invalid_payment_requirements",
        asyncio.run,
        create_payment_async(Rpc().async_client(), PAYER, big_offer, max_amount=12345),
    )
    assert signatures == []

    # Oversized header & body are refused on decode.
    refuses(
        "malformed_message",
        parse_payment_required,
        {"PAYMENT-REQUIRED": "A" * (64 * 1024 + 1)},
    )
    refuses(
        "malformed_message",
        PaymentPayload.from_headers,
        {"PAYMENT-SIGNATURE": "A" * (64 * 1024 + 1)},
    )
    refuses(
        "malformed_message",
        decode_payment_response,
        httpx.Response(200, headers={"PAYMENT-RESPONSE": "A" * (64 * 1024 + 1)}),
    )
    refuses(
        "malformed_message",
        parse_payment_required,
        {},
        '{"x402Version":1,"accepts":[],"pad":"' + ("a" * (256 * 1024)) + '"}',
    )
