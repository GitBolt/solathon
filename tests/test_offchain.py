"""Tests for solathon.offchain. None of them uses the network or the Solana CLI.

``CLI_SIGNATURES`` were made by ``solana sign-offchain-message`` 2.3.13. The full
version 0 and version 1 bytes come from ``@solana/offchain-messages`` 8.7.0, and
the sign-in texts from ``createSignInMessageText`` of
``@solana/wallet-standard-util`` 1.2.0.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from solathon import Keypair, PublicKey
from solathon.offchain import (
    SIGNING_DOMAIN,
    OffchainMessageFormat,
    SignInInput,
    create_sign_in_message,
    decode_offchain_message,
    encode_offchain_message,
    parse_sign_in_message,
    sign_offchain_message,
    verify_offchain_message,
    verify_sign_in,
    verify_wallet_signature,
)

WALLET = Keypair.from_seed(bytes([7] * 32))
OTHER = Keypair.from_seed(bytes([1] * 32))
RUSSIAN = "Тестовое сообщение"

CLI_SIGNATURES = [
    (
        "hello solana",
        "41USxkafnw4x9Did4MFUH7jmME2sUnuug3xwPDKsCYG3cxvVrrecH1daB9CZhjCuzt4PsduLM4t87FVdQaAPhXNL",
    ),
    (
        "héllo wörld",
        "5BpZ3CLkDi9EcWFERppNwYZs2XNmkrLszPRMiM7aRB9ZqE3SXr5W2pUhBWJnfe7szm4Nf2FYE8sKQUeKEZsNrFUw",
    ),
    (
        "a\nb",
        "4m5DAWZ4xx7Sh2TXWd4aZTfeKWwoUQ4fR3BuAux8t4z2GzAbEUdSBxbUmFGVbJBgALRN39bSFzYVSxjS6xeeb38g",
    ),
    (
        "x" * 1212,
        "21GHcTyE88z5BURExJ1u9n8e22Bc94V3R3r668CLie5GDCffsUPoCB9A5wMWwD8nuoeyLaRr58PxE3a2nqw2cVFV",
    ),
    (
        "x" * 1213,
        "5hoYVhywqSLmrnLKhs7ckLWDGehvQHMB9dodjMxNemZreW5DNwN9fk7pWXB81uQHBetDsYjJJCZdLbFjF2o31m4D",
    ),
    (
        "é" * 606,
        "3H7KhAfhs1tDVRbjuvXZYFL8ZN72hg5Nz9FGviyoCHhppJHzKgqV7ULNcnHxh3oW5vmgZkKChSYC6n4owdLHkqy7",
    ),
    (
        "é" * 607,
        "vaDL28amVNJH9DGZxght9343p7DDSihCM85NiTWnvJaDBqqUUZqqRD3u7dyC69CaCaLjsDAtwK6rkF3gPReE1av",
    ),
    (
        "x" * 65515,
        "5dXhyxjPxSRb69raq6YgCTshBugAk8cG5i7K8UJFFm9TJtDp5qfDQFKqPuRn9HNTsJnQ5ZqwESpb9kMnKNvKe14Q",
    ),
]

KIT_SIGNERS = [
    "AKnL4NNf3DGWZJS6cPknBuEGnVsV4A4m5tgebLHaRSZ9",
    "7XsCCfiJiyb1dJm6jCKNSPvALL18x94BaggN2Kekbi8T",
]
KIT_DOMAIN = "9hSR6S7WPtxmTojgo6GG3k4yDPecgJY292j7xrsUGWBu"
KIT_V0 = bytes.fromhex(
    "ff736f6c616e61206f6666636861696e008139770ea87d175f56a35466c34c7ecccb8d8a91b4ee37"
    "a25df60f5b8fc9b39401028a88e3dd7409f195fd52db2d3cba5d72ca6709bf1d94121bf3748801b4"
    "0f6f5c610e4ca3e879b5bf2ec7d71da9da32a0621b902ef59de4fcbd7e4fdc080471942300d0a2d0"
    "b5d181d182d0bed0b2d0bed0b520d181d0bed0bed0b1d189d0b5d0bdd0b8d0b5"
)
KIT_V1 = bytes.fromhex(
    "ff736f6c616e61206f6666636861696e0102610e4ca3e879b5bf2ec7d71da9da32a0621b902ef59d"
    "e4fcbd7e4fdc080471948a88e3dd7409f195fd52db2d3cba5d72ca6709bf1d94121bf3748801b40f"
    "6f5cd0a2d0b5d181d182d0bed0b2d0bed0b520d181d0bed0bed0b1d189d0b5d0bdd0b8d0b5"
)


# ------------------------------------------------------- off-chain messages


@pytest.mark.parametrize(("text", "signature"), CLI_SIGNATURES)
def test_signatures_equal_the_solana_cli(text, signature):
    assert str(sign_offchain_message(WALLET, text)) == signature
    assert verify_offchain_message(WALLET.public_key, text, signature)
    assert not verify_offchain_message(WALLET.public_key, text + "!", signature)
    assert not verify_offchain_message(OTHER.public_key, text, signature)


def test_cli_layout_bytes():
    # Vectors of the solana-offchain-message crate.
    assert encode_offchain_message("Test Message") == (
        SIGNING_DOMAIN + b"\x00\x00\x0c\x00Test Message"
    )
    encoded = encode_offchain_message(RUSSIAN)
    assert encoded == SIGNING_DOMAIN + b"\x00\x01\x23\x00" + RUSSIAN.encode()
    decoded = decode_offchain_message(encoded)
    assert decoded.layout == "cli"
    assert decoded.message == RUSSIAN
    assert decoded.format is OffchainMessageFormat.LIMITED_UTF8
    assert decoded.signers == () and decoded.application_domain is None


def test_full_v0_layout_equals_kit():
    encoded = encode_offchain_message(
        RUSSIAN, layout="v0", signers=KIT_SIGNERS, application_domain=KIT_DOMAIN
    )
    assert encoded == KIT_V0
    decoded = decode_offchain_message(encoded)
    assert (decoded.layout, decoded.message, decoded.format) == ("v0", RUSSIAN, 1)
    assert [str(key) for key in decoded.signers] == KIT_SIGNERS
    assert decoded.application_domain == PublicKey(KIT_DOMAIN)._bytes


def test_v1_layout_equals_kit_and_sorts_signers():
    for signers in (KIT_SIGNERS, KIT_SIGNERS[::-1]):
        assert encode_offchain_message(RUSSIAN, layout="v1", signers=signers) == KIT_V1
    decoded = decode_offchain_message(KIT_V1)
    assert (decoded.layout, decoded.message, decoded.format) == ("v1", RUSSIAN, None)
    assert [str(key) for key in decoded.signers] == KIT_SIGNERS[::-1]


@pytest.mark.parametrize(
    ("layout", "ledger", "extended"), [("cli", 1212, 65515), ("v0", 1147, 65450)]
)
def test_length_limits(layout, ledger, extended):
    signers = [] if layout == "cli" else [WALLET.public_key]

    def encode(length, message_format=None):
        data = encode_offchain_message(
            "x" * length, layout=layout, signers=signers, message_format=message_format
        )
        return decode_offchain_message(data).format

    assert encode(ledger) == encode(ledger, 0) == 0
    assert encode(ledger, 1) == 1
    assert encode(ledger + 1) == encode(extended) == 2
    for message_format in (0, 1):
        with pytest.raises(ValueError, match="allows 1232"):
            encode(ledger + 1, message_format)
    with pytest.raises(ValueError, match="allows 65535"):
        encode(extended + 1)


@pytest.mark.parametrize(
    ("message", "options"),
    [
        ("", {}),
        (b"\xff", {}),
        ("é", {"message_format": 0}),
        ("a\nb", {"message_format": 0}),
        ("a", {"message_format": 3}),
        ("a", {"layout": "v2"}),
        ("a", {"signers": [KIT_DOMAIN]}),
        ("a", {"application_domain": KIT_DOMAIN}),
        ("a", {"layout": "v0"}),
        ("a", {"layout": "v1"}),
        ("a", {"layout": "v1", "signers": [KIT_DOMAIN] * 2}),
        ("a", {"layout": "v1", "signers": [KIT_DOMAIN], "message_format": 0}),
        ("a", {"layout": "v0", "signers": [KIT_DOMAIN] * 256}),
    ],
)
def test_encode_refuses(message, options):
    with pytest.raises(ValueError):
        encode_offchain_message(message, **options)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"hello",
        SIGNING_DOMAIN,
        SIGNING_DOMAIN + b"\x02abc",
        SIGNING_DOMAIN + b"\x00\x00\x00\x00",
        SIGNING_DOMAIN + b"\x00\x00\x03\x00ab",
        SIGNING_DOMAIN + b"\x00\x00\x01\x00ab",
        SIGNING_DOMAIN + b"\x00\x00\x01\x00\n",
        SIGNING_DOMAIN + b"\x00\x01\x01\x00\xff",
        SIGNING_DOMAIN + b"\x00\x03\x01\x00a",
        SIGNING_DOMAIN + b"\x01\x00a",
        SIGNING_DOMAIN + b"\x01\x02" + bytes([2] * 32 + [1] * 32) + b"a",
        SIGNING_DOMAIN + b"\x01\x02" + bytes(64) + b"a",
        KIT_V0[:-1],
        KIT_V0 + b"a",
        KIT_V1[:50],
    ],
)
def test_decode_refuses(data):
    with pytest.raises(ValueError):
        decode_offchain_message(data)


def test_decode_with_an_explicit_layout():
    assert decode_offchain_message(KIT_V0, layout="v0").message == RUSSIAN
    for data, layout in ((KIT_V0, "cli"), (KIT_V0, "v1"), (KIT_V1, "v0"), (b"", "x")):
        with pytest.raises(ValueError):
            decode_offchain_message(data, layout=layout)


def test_ambiguous_version_0_data_needs_a_layout():
    # The start of the application domain also reads as a cli format and length.
    text = "x" * 40
    # 29 domain bytes follow, then format, count, one key, the length and the text.
    length = 29 + 1 + 1 + 32 + 2 + len(text)
    domain = b"\x01" + length.to_bytes(2, "little") + b"a" * 29
    data = encode_offchain_message(
        text,
        layout="v0",
        signers=[PublicKey(b"k" * 32)],
        application_domain=PublicKey(domain),
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        decode_offchain_message(data)
    assert decode_offchain_message(data, layout="v0").message == text
    assert decode_offchain_message(data, layout="cli").message.endswith(text)


@pytest.mark.parametrize("layout", ["v0", "v1"])
def test_several_signers(layout):
    signers = [WALLET.public_key, OTHER.public_key]
    options = {"layout": layout, "signers": signers}
    for keypair in (WALLET, OTHER):
        signature = sign_offchain_message(keypair, "both agree", **options)
        key = keypair.public_key
        assert verify_offchain_message(key, "both agree", signature, **options)
        assert not verify_offchain_message(key, "both agree", signature)
        assert not verify_offchain_message(key, "both agree", signature, layout=layout)
    stranger = Keypair.from_seed(bytes([3] * 32))
    with pytest.raises(ValueError, match="include"):
        sign_offchain_message(stranger, "both agree", **options)
    with pytest.raises(ValueError, match="include"):
        verify_offchain_message(stranger.public_key, "both agree", signature, **options)


def test_verify_offchain_message_bad_input():
    assert not verify_offchain_message(WALLET.public_key, "", bytes(64))
    assert not verify_offchain_message(WALLET.public_key, "hi", b"short")
    with pytest.raises(ValueError):
        verify_offchain_message(WALLET.public_key, "hi", bytes(64), layout="v9")


# --------------------------------------------------------- wallet signatures


def test_wallet_signature_forms():
    message = "log in: 8f3a"
    signature = WALLET.sign_message(message)
    raw = bytes(signature)
    encoded = base64.b64encode(raw).decode()
    forms = (signature, raw, bytearray(raw), str(signature), encoded, encoded[:-2])
    for form in forms:
        assert verify_wallet_signature(WALLET.public_key, message, form)
        assert verify_wallet_signature(str(WALLET.public_key), message.encode(), form)
        assert not verify_wallet_signature(WALLET.public_key, "other", form)
        assert not verify_wallet_signature(OTHER.public_key, message, form)


@pytest.mark.parametrize(
    "signature", ["", "0OIl", "é", "1" * 500, b"", bytes(63), bytes(64), b"\xff" * 64]
)
def test_malformed_wallet_signatures_are_false(signature):
    assert verify_wallet_signature(WALLET.public_key, "hi", signature) is False


def test_wallet_signature_wrong_types():
    with pytest.raises(TypeError):
        verify_wallet_signature(WALLET.public_key, "hi", 5)
    with pytest.raises(TypeError):
        verify_wallet_signature(WALLET.public_key, 5, bytes(64))
    with pytest.raises(ValueError):
        verify_wallet_signature("nope", "hi", bytes(64))


# ------------------------------------------------------ Sign-In With Solana

ADDRESS = "7XsCCfiJiyb1dJm6jCKNSPvALL18x94BaggN2Kekbi8T"
OPTIONAL_FIELDS = {
    "statement": "Sign in, please: “héllo” 100%",
    "uri": "https://example.com/login?a=1&b=2",
    "version": "1",
    "chain_id": "solana:mainnet",
    "nonce": "8f3a91bcD2",
    "issued_at": "2026-01-01T00:00:00Z",
    "expiration_time": "2026-01-01T00:05:00.000Z",
    "not_before": "2025-12-31T23:59:00+00:00",
    "request_id": "req-1/x",
}
HEAD = f"example.com wants you to sign in with your Solana account:\n{ADDRESS}"


def sign_in_matrix():
    """Every combination of the optional fields, in the order JavaScript used."""
    resources = [["https://example.com/tos", "ipfs://bafy"], [], ["a"]]
    for mask in range(1 << (len(OPTIONAL_FIELDS) + 1)):
        chosen = {
            name: value
            for bit, (name, value) in enumerate(OPTIONAL_FIELDS.items())
            if mask >> bit & 1
        }
        for listed in resources if mask >> 9 & 1 else [None]:
            yield SignInInput(
                domain="example.com:8080", address=ADDRESS, resources=listed, **chosen
            )


def test_sign_in_text_equals_javascript_for_every_field_combination():
    # The digest is of the 2048 texts from createSignInMessageText.
    texts = []
    for request in sign_in_matrix():
        text = create_sign_in_message(request)
        assert parse_sign_in_message(text) == request
        texts.append(text)
    assert len(texts) == 2048
    assert hashlib.sha256("\0".join(texts).encode()).hexdigest() == (
        "88d07c78ac84fab6899f7b02f3738d771c26f1a9a199b630863d36ee5a9ad95c"
    )


@pytest.mark.parametrize(
    ("options", "body"),
    [
        ({}, ""),
        ({"statement": "Hi"}, "\n\nHi"),
        ({"statement": "", "nonce": "x"}, "\n\nNonce: x"),
        ({"resources": []}, "\n\nResources:"),
        (
            {"statement": "Hi", "version": "1", "resources": ["a", "b"]},
            "\n\nHi\n\nVersion: 1\nResources:\n- a\n- b",
        ),
        (
            {"uri": "https://example.com", "chain_id": "mainnet", "request_id": "7"},
            "\n\nURI: https://example.com\nChain ID: mainnet\nRequest ID: 7",
        ),
    ],
)
def test_sign_in_text(options, body):
    request = SignInInput(domain="example.com", address=ADDRESS, **options)
    assert create_sign_in_message(request) == HEAD + body


@pytest.mark.parametrize(
    "text",
    [
        "",
        "hello",
        HEAD.split("\n")[0],
        HEAD.replace("example.com", ""),
        HEAD + "\n",
        HEAD + "\nNonce: x",
        HEAD + "\n\nNonce: x\n",
        HEAD + "\n\nNonce: x\nURI: y",
        HEAD + "\n\nNonce: x\nNonce: y",
        HEAD + "\n\nHi\nthere\n\nNonce: x",
        HEAD + "\n\nHi\n\nthere",
        HEAD + "\n\nResources:\n-a",
        HEAD + "\n\n\n\nNonce: x",
    ],
)
def test_malformed_sign_in_text(text):
    with pytest.raises(ValueError):
        parse_sign_in_message(text)
    signature = WALLET.sign_message(text)
    result = verify_sign_in(
        SignInInput("example.com"), text, signature, WALLET.public_key
    )
    assert not result and result.reason == "malformed_message"


def test_sign_in_input():
    with pytest.raises(ValueError, match="domain"):
        SignInInput(domain="")
    with pytest.raises(TypeError):
        SignInInput(domain="a", nonce=5)
    with pytest.raises(TypeError):
        SignInInput(domain="a", resources="https://a")
    with pytest.raises(ValueError, match="address"):
        create_sign_in_message(SignInInput(domain="a"))
    for field in ("statement", "nonce", "domain"):
        options = {"domain": "a", "address": ADDRESS, field: "x\nNonce: fake"}
        with pytest.raises(ValueError, match="line break"):
            create_sign_in_message(SignInInput(**options))
    request = SignInInput(
        "a", PublicKey(ADDRESS), chain_id="devnet", not_before="t", resources=["r"]
    )
    assert json.loads(json.dumps(request.to_dict())) == {
        "domain": "a",
        "address": ADDRESS,
        "chainId": "devnet",
        "notBefore": "t",
        "resources": ["r"],
    }


NOW = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
REQUEST = SignInInput(
    domain="example.com",
    statement="Log in",
    nonce="8f3a91bc",
    issued_at="2026-01-01T00:00:00Z",
    expiration_time="2026-01-01T00:05:00Z",
    not_before="2026-01-01T00:00:00Z",
)


def answer(request=REQUEST, keypair=WALLET, address=None):
    text = create_sign_in_message(
        replace(request, address=address or str(keypair.public_key))
    )
    return text.encode(), bytes(keypair.sign_message(text)), keypair.public_key


def test_sign_in_accepted():
    result = verify_sign_in(REQUEST, *answer(), now=NOW)
    assert result.ok and result and result.reason is None
    assert result.sign_in.address == str(WALLET.public_key)
    known = replace(REQUEST, address=str(WALLET.public_key))
    assert verify_sign_in(known, *answer(), now=NOW)


def refuse(reason, expected, reply, now=NOW):
    result = verify_sign_in(expected, *reply, now=now)
    assert not result and not result.ok
    assert result.reason == reason
    assert result.detail


def test_sign_in_refused():
    text, signature, key = answer()
    refuse("invalid_signature", REQUEST, (text + b"!", signature, key))
    refuse("invalid_signature", REQUEST, (text, b"", key))
    refuse("invalid_signature", REQUEST, (text, signature, OTHER.public_key))
    refuse("invalid_signature", REQUEST, (text, signature, "not a key"))
    # A valid signature by another wallet over a message naming this one.
    stolen = answer(keypair=OTHER, address=str(WALLET.public_key))
    refuse("address_mismatch", REQUEST, stolen)
    refuse(
        "address_mismatch",
        replace(REQUEST, address=str(OTHER.public_key)),
        answer(),
    )
    phishing = answer(replace(REQUEST, domain="examp1e.com"))
    refuse("domain_mismatch", REQUEST, phishing)
    refuse("field_mismatch", REQUEST, answer(replace(REQUEST, nonce="other123")))
    refuse("field_mismatch", REQUEST, answer(replace(REQUEST, expiration_time=None)))
    refuse("field_mismatch", REQUEST, answer(replace(REQUEST, resources=["x"])))


def test_sign_in_times():
    reply = answer()
    refuse("expired", REQUEST, reply, datetime(2026, 1, 1, 0, 5, tzinfo=UTC))
    early = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
    refuse("not_yet_valid", REQUEST, reply, early)
    assert verify_sign_in(REQUEST, *reply, now=datetime(2026, 1, 1, tzinfo=UTC))
    for bad in ("soon", "2026-01-01T00:05:00"):
        request = replace(REQUEST, expiration_time=bad)
        refuse("invalid_time", request, answer(request))
    # Without ``now`` the real clock is used.
    past = replace(REQUEST, expiration_time="2020-01-01T00:00:00Z")
    refuse("expired", past, answer(past), None)
    with pytest.raises(ValueError, match="time zone"):
        verify_sign_in(REQUEST, *reply, now=datetime(2026, 1, 1))


@pytest.mark.parametrize(
    "separator",
    ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"),
)
def test_sign_in_rejects_all_line_breaks(separator):
    with pytest.raises(ValueError, match="line break"):
        SignInInput(
            domain="example.com",
            address=ADDRESS,
            statement=f"Log in{separator}Nonce: fake",
        )
    with pytest.raises(ValueError, match="line break"):
        SignInInput(
            domain="example.com",
            address=ADDRESS,
            resources=[f"https://example.com{separator}Nonce: fake"],
        )
    for field in (
        "domain",
        "address",
        "uri",
        "version",
        "chain_id",
        "nonce",
        "issued_at",
        "expiration_time",
        "not_before",
        "request_id",
    ):
        with pytest.raises(ValueError, match="line break"):
            SignInInput(
                **{
                    "domain": "example.com",
                    "address": ADDRESS,
                    field: f"val{separator}x",
                }
            )

    signed_text = f"{HEAD}\n\nLog in{separator}Nonce: fake"
    with pytest.raises(ValueError):
        parse_sign_in_message(signed_text)
    signature = WALLET.sign_message(signed_text)
    result = verify_sign_in(
        SignInInput("example.com"), signed_text, signature, WALLET.public_key
    )
    assert not result and result.reason == "malformed_message"


def test_sign_in_rejects_ambiguous_statements_and_empty_fields():
    for statement in ("Nonce: abcdefgh", "Resources:", "URI: https://example.com"):
        with pytest.raises(ValueError, match="field"):
            SignInInput("example.com", ADDRESS, statement=statement)

    # statement="" normalizes to None so round-tripping stays unambiguous
    empty_stmt = SignInInput("example.com", ADDRESS, statement="", nonce="x")
    assert empty_stmt.statement is None
    assert parse_sign_in_message(create_sign_in_message(empty_stmt)) == empty_stmt

    for field in (
        "address",
        "uri",
        "version",
        "chain_id",
        "nonce",
        "issued_at",
        "expiration_time",
        "not_before",
        "request_id",
    ):
        with pytest.raises(ValueError, match="empty"):
            SignInInput(**{"domain": "example.com", "address": ADDRESS, field: ""})

    with pytest.raises(ValueError, match="empty"):
        SignInInput("example.com", ADDRESS, resources=[""])
