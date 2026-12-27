"""Regression tests for the core primitives, messages, and transactions.

Expected values marked ``SOLDERS_*`` (and the literals next to them) were generated
with solders 0.26 and are hard-coded so the suite never depends on it.
"""

from __future__ import annotations

import base64
import os
import pickle
import random
import subprocess
import sys
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from solathon import Keypair, PublicKey, Signature
from solathon.core.base58 import b58decode, b58encode_str
from solathon.core.instructions import AccountMeta, Instruction
from solathon.core.message import (
    CompiledInstruction,
    Message,
    MessageHeader,
    decode_length_at,
    encode_length,
)
from solathon.transaction import Transaction
from solathon.utils import (
    RPCRequestError,
    lamport_to_sol,
    lamport_to_sol_decimal,
    sol_to_lamport,
    unwrap_rpc_response,
    verify_signature,
)
from solathon.versioned import (
    AddressLookupTableAccount,
    MessageV0,
    MessageV1,
    TransactionConfig,
    VersionedTransaction,
)

PAYER = Keypair.from_seed(b"\x01" * 32)
COSIGNER = Keypair.from_seed(b"\x02" * 32)
OTHER = Keypair.from_seed(b"\x03" * 32)
BLOCKHASH = b58encode_str(b"\x07" * 32)

SOLDERS_V0_WIRE = bytes.fromhex(
    "022cbd91978abf27966d7f4216f9bb340e7cf1aaf42aa15d96cb31f07dd23a6a2729e260e225"
    "90a90ac2318521789681947930455609a07a92ebd662d4d87c80048d9304875f98c7c176997b"
    "d039f727c52b66d972e1ea931afdcba5415aa3cbe67e5bdd9c09c520dfa2bc481a7a0485bc6e"
    "a11f50dcf448d242028f4a515b0b0d80020101048a88e3dd7409f195fd52db2d3cba5d72ca67"
    "09bf1d94121bf3748801b40f6f5c8139770ea87d175f56a35466c34c7ecccb8d8a91b4ee37a2"
    "5df60f5b8fc9b394505050505050505050505050505050505050505050505050505050505050"
    "5050515151515151515151515151515151515151515151515151515151515151515107070707"
    "07070707070707070707070707070707070707070707070707070707020204050104058201"
    + "aa"
    * 130
    + "0302040200026060606060606060606060606060606060606060606060606060606060606060"
    "0101006161616161616161616161616161616161616161616161616161616161616161000101"
)

SOLDERS_LEGACY_WIRE = bytes.fromhex(
    "0232059ed3fc6b739af3a7eb708b77cb79814da1976498925771f7dce032513112753b8b0f9a"
    "cd1e5f5e2c28a3f4d82d4a29310c2cc765a8ca06b5a5dab690ef022c91a84c77eefa8588d5bb"
    "e5189799aa9ec3232e3da9d4dac70c4e923f0c55013965583c5579c4fb3e20b10d3f92d118e4"
    "5a32e94c2ff7571c06fe7693837209020102068a88e3dd7409f195fd52db2d3cba5d72ca6709"
    "bf1d94121bf3748801b40f6f5c8139770ea87d175f56a35466c34c7ecccb8d8a91b4ee37a25d"
    "f60f5b8fc9b39420202020202020202020202020202020202020202020202020202020202020"
    "2050505050505050505050505050505050505050505050505050505050505050501010101010"
    "1010101010101010101010101010101010101010101010101010105151515151515151515151"
    "5151515151515151515151515151515151515151510707070707070707070707070707070707"
    "070707070707070707070707070707020304040102048201" + "aa" * 130 + "0502020300"
)


def _key(byte: int) -> PublicKey:
    return PublicKey(bytes([byte]) * 32)


PROGRAM = _key(0x09)


def _cosigned_instruction() -> Instruction:
    return Instruction([AccountMeta(COSIGNER.public_key, True, False)], PROGRAM, b"x")


def _legacy(signers: list[Keypair], *instructions: Instruction) -> Transaction:
    return Transaction(
        fee_payer=PAYER.public_key,
        signers=signers,
        recent_blockhash=BLOCKHASH,
        instructions=instructions or [_cosigned_instruction()],
    )


def _versioned(signers: list[Keypair]) -> VersionedTransaction:
    message = MessageV0.compile(PAYER.public_key, [_cosigned_instruction()], BLOCKHASH)
    return VersionedTransaction(message, signers)


# --- Reference vectors -------------------------------------------------------


def test_primitives_match_reference_vectors() -> None:
    raw = bytes(3) + bytes(range(1, 30))
    assert b58encode_str(raw) == "1113ev7KArKmSeNWXoiX44de25oM4BcoUZHC9RfTFS"
    assert b58decode("1113ev7KArKmSeNWXoiX44de25oM4BcoUZHC9RfTFS") == raw

    address, bump = PublicKey.find_program_address([b"vault", bytes(32)], PROGRAM)
    assert (str(address), bump) == (
        "6p73EuMow8tVxiJUJ3f1tfEDWg1G2nTwSHj35agSVmsv",
        255,
    )
    assert (
        str(PublicKey.create_with_seed(_key(1), "se\u00e9d", PROGRAM))
        == "ESZSavKC2HKqhLQQeuDkbbemXxfKFLzXUvRwMWD48oai"
    )


@pytest.mark.parametrize(
    ("y", "expected"),
    [
        (0, True),
        (1, True),
        (2, False),
        (3, True),
        (2**255 - 20, True),  # p - 1
        (2**255 - 19, True),  # non-canonical 0
        (2**255 - 18, True),  # non-canonical 1
        (2**255 - 17, False),  # non-canonical 2
        (2**255, True),  # sign bit only
        (2**255 + 1, True),  # x = 0 with the sign bit set
        (2**256 - 1, True),
    ],
)
def test_curve_check_matches_reference_on_edge_encodings(
    y: int, expected: bool
) -> None:
    assert PublicKey(y.to_bytes(32, "little")).is_on_curve() is expected


@pytest.mark.parametrize(
    ("value", "encoded"),
    [
        (0, "00"),
        (127, "7f"),
        (128, "8001"),
        (16383, "ff7f"),
        (16384, "808001"),
        (65535, "ffff03"),
    ],
)
def test_shortvec_boundaries(value: int, encoded: str) -> None:
    raw = bytes.fromhex(encoded)
    assert encode_length(value) == raw
    assert decode_length_at(raw, 0) == (value, len(raw))


@pytest.mark.parametrize(
    "encoded", ["", "80", "8000", "ff00", "8080", "808000", "808004", "ffff83"]
)
def test_shortvec_rejects_truncated_overlong_and_oversized(encoded: str) -> None:
    with pytest.raises(ValueError):
        decode_length_at(bytes.fromhex(encoded), 0)


def test_v0_lookup_compile_matches_reference_wire() -> None:
    instructions = [
        Instruction(
            [
                AccountMeta(_key(0x10), False, False),
                AccountMeta(COSIGNER.public_key, True, False),
                AccountMeta(_key(0x20), False, True),
                AccountMeta(_key(0x10), False, False),
            ],
            _key(0x50),
            b"\xaa" * 130,
        ),
        Instruction(
            [
                AccountMeta(_key(0x20), False, False),
                AccountMeta(_key(0x50), False, True),
            ],
            _key(0x51),
        ),
    ]
    # The first table also lists both programs and a signer: none may be looked up.
    tables = [
        AddressLookupTableAccount(
            _key(0x60), [_key(0x51), _key(0x20), COSIGNER.public_key, _key(0x50)]
        ),
        AddressLookupTableAccount(_key(0x61), [_key(0x20), _key(0x10)]),
    ]
    message = MessageV0.compile(PAYER.public_key, instructions, BLOCKHASH, tables)
    transaction = VersionedTransaction(message, [PAYER, COSIGNER])
    transaction.sign()

    assert transaction.serialize() == SOLDERS_V0_WIRE
    assert VersionedTransaction.from_buffer(SOLDERS_V0_WIRE).serialize() == (
        SOLDERS_V0_WIRE
    )


def test_legacy_reference_wire_round_trips() -> None:
    transaction = Transaction.from_buffer(SOLDERS_LEGACY_WIRE)
    assert transaction.verify_signatures()
    assert transaction.serialize() == SOLDERS_LEGACY_WIRE


@pytest.mark.parametrize(
    ("parser", "wire"),
    [
        (Transaction, SOLDERS_LEGACY_WIRE),
        (VersionedTransaction, SOLDERS_V0_WIRE),
    ],
)
def test_every_truncation_and_trailing_byte_is_a_value_error(
    parser: type[Transaction] | type[VersionedTransaction], wire: bytes
) -> None:
    for end in range(len(wire)):
        with pytest.raises(ValueError):
            parser.from_buffer(wire[:end])
    with pytest.raises(ValueError):
        parser.from_buffer(wire + b"\x00")


# --- Signature trust cache ---------------------------------------------------


def test_v0_full_serialize_rejects_missing_signature_after_partial() -> None:
    transaction = _versioned([PAYER])
    transaction.sign()
    transaction.serialize(require_all_signatures=False)

    with pytest.raises(ValueError, match="invalid or incomplete"):
        transaction.serialize()


def test_v0_duplicate_signer_does_not_hide_missing_signature() -> None:
    transaction = _versioned([PAYER, PAYER])
    transaction.sign()

    with pytest.raises(ValueError, match="invalid or incomplete"):
        transaction.serialize()
    assert transaction.serialize(require_all_signatures=False)


def test_v0_duplicate_signer_does_not_hide_forged_signature() -> None:
    transaction = _versioned([PAYER, PAYER])
    transaction.signatures[1] = b"\x01" * 64
    transaction.sign()

    with pytest.raises(ValueError, match="invalid or incomplete"):
        transaction.serialize()
    with pytest.raises(ValueError, match="present"):
        transaction.serialize(require_all_signatures=False)


def test_legacy_sign_does_not_trust_a_preexisting_forged_signature() -> None:
    complete = _legacy([PAYER, COSIGNER])
    complete.sign()
    wire = bytearray(complete.serialize())
    wire[1 + 64] ^= 1  # corrupt the cosigner's signature

    transaction = Transaction.from_buffer(bytes(wire), signers=[PAYER])
    transaction.sign()

    with pytest.raises(ValueError, match="invalid or incomplete"):
        transaction.serialize()
    with pytest.raises(ValueError, match="invalid or incomplete"):
        transaction.serialize(require_all_signatures=False)


# --- Legacy transaction state ------------------------------------------------


def test_legacy_accepts_typed_signatures() -> None:
    transaction = _legacy([PAYER])
    transaction.sign()
    signature = COSIGNER.sign_message(transaction.compile_transaction())
    transaction.add_signature(COSIGNER.public_key, signature)  # type: ignore[arg-type]

    assert transaction.signatures[1].signature == bytes(signature)
    assert transaction.verify_signatures()
    assert Transaction.from_buffer(transaction.serialize()).verify_signatures()


def test_replacing_instructions_drops_signers_only_they_required() -> None:
    transaction = _legacy([PAYER])
    transaction.compile_transaction()
    transaction.instructions = [Instruction([], PROGRAM, b"x")]
    transaction.sign()

    fresh = _legacy([PAYER], Instruction([], PROGRAM, b"x"))
    fresh.sign()
    assert transaction.serialize() == fresh.serialize()


def test_replacing_fee_payer_drops_the_previous_one() -> None:
    transaction = Transaction(
        fee_payer=PAYER.public_key,
        recent_blockhash=BLOCKHASH,
        instructions=[Instruction([], PROGRAM, b"x")],
    )
    transaction.compile_transaction()
    transaction.fee_payer = OTHER.public_key
    message = Message.from_buffer(transaction.compile_transaction())

    assert message.header == MessageHeader(1, 0, 1)
    assert message.account_keys == [OTHER.public_key, PROGRAM]


def test_explicit_signers_survive_recompilation() -> None:
    transaction = _legacy([PAYER, OTHER], Instruction([], PROGRAM, b"x"))
    transaction.compile_transaction()
    transaction.add_instructions(_cosigned_instruction())
    transaction.compile_transaction()
    transaction.recent_blockhash = b58encode_str(b"\x08" * 32)
    transaction.compile_transaction()

    assert {pair.public_key for pair in transaction.signatures} == {
        PAYER.public_key,
        OTHER.public_key,
        COSIGNER.public_key,
    }


def test_in_place_data_mutation_invalidates_the_compiled_message() -> None:
    data = bytearray(b"\x01")
    transaction = _legacy([PAYER], Instruction([], PROGRAM, data))  # type: ignore[arg-type]
    assert transaction.compile_transaction()[-1] == 1
    data[0] = 2
    assert transaction.compile_transaction()[-1] == 2


@pytest.mark.parametrize(
    "message",
    [
        Message(MessageHeader(2, 0, 0), [PAYER.public_key], [], BLOCKHASH),
        Message(
            MessageHeader(1, 0, 0),
            [PAYER.public_key],
            [CompiledInstruction(b"\x05", 0, b"")],
            BLOCKHASH,
        ),
        Message(
            MessageHeader(1, 0, 0),
            [PAYER.public_key],
            [CompiledInstruction(b"", 5, b"")],
            BLOCKHASH,
        ),
    ],
)
def test_populate_rejects_out_of_range_indexes(message: Message) -> None:
    signatures = [bytes(64)] * message.header.num_required_signatures
    with pytest.raises(ValueError, match="out of bounds"):
        Transaction.populate(message, signatures)


# --- Keys and signatures -----------------------------------------------------


@pytest.mark.parametrize(
    "value", [PAYER.public_key, PAYER.sign_message(b"x")], ids=["pubkey", "signature"]
)
def test_pickled_values_hash_correctly_in_another_process(
    value: PublicKey | Signature,
) -> None:
    hash(value)  # populate the per-process cached hash before pickling
    script = (
        "import pickle, sys\n"
        "value = pickle.loads(bytes.fromhex(sys.argv[1]))\n"
        "assert value in {type(value)(bytes(value))}\n"
    )
    for seed in ("1", "2"):
        subprocess.run(
            [sys.executable, "-c", script, pickle.dumps(value).hex()],
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
    assert pickle.loads(pickle.dumps(value)) == value


def test_public_key_supports_every_ordering_operator() -> None:
    low, high = _key(1), _key(2)
    assert low < high and low <= high and low <= _key(1)
    assert high > low and high >= low and high >= _key(2)
    assert not high <= low


def test_keypair_is_hashable_consistently_with_equality() -> None:
    assert len({PAYER, Keypair.from_seed(b"\x01" * 32), OTHER}) == 2


@pytest.mark.parametrize("kind", [PublicKey, Signature])
def test_oversized_base58_is_rejected_without_decoding(
    kind: type[PublicKey] | type[Signature],
) -> None:
    # Invalid characters would be reported first if the text were decoded.
    with pytest.raises(ValueError, match="too long"):
        kind("0" * 200_000)


# --- Amount and RPC helpers --------------------------------------------------


def test_lamport_conversion_ignores_the_ambient_decimal_context() -> None:
    with localcontext() as context:
        context.prec = 6
        assert sol_to_lamport("1.234567891") == 1_234_567_891
        assert lamport_to_sol_decimal(1_234_567_891) == Decimal("1.234567891")
        assert lamport_to_sol(1_234_567_891) == 1.234567891


@pytest.mark.parametrize(
    "value",
    [
        "1.0000000000000000000000000000001",
        "0.0000000010000000000000000000000000000000000001",
        "1." + "0" * 100 + "1",
    ],
)
def test_long_fractional_amounts_are_not_rounded(value: str) -> None:
    with pytest.raises(ValueError, match="fractional lamports"):
        sol_to_lamport(value)


def test_huge_amount_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="unsigned"):
        sol_to_lamport("1e999999")


def test_non_object_rpc_error_is_reported() -> None:
    with pytest.raises(RPCRequestError, match="boom"):
        unwrap_rpc_response({"error": "boom"})  # type: ignore[typeddict-item]


# --- Transaction v1 (SIMD-0385) ----------------------------------------------

# Copied unmodified from finalized mainnet blocks 486480265 and 486480660.
MAINNET_V1_TRANSACTIONS = [
    # priority fee, compute unit limit and loaded data size limit
    pytest.param(
        "gQEAAQ8AAADBp989vF5CxZhuhwPV9qF7ouI8ycTtmMzdEUw0lnLn4gEDwxnNxf/////FknhHWXIN"
        "4t7niBDh1Zm3MJ8w3JU6+u+LjSuo2fGEX2R0uJhHnZK15aMJxPS4S0sB1wTaWuqJkwloGfZKAvdX"
        "JHoeJzNoY5iNbKgT2jEcJ/lZlSdrkFHoRAEAAAAAAAAYAAAAcQMAAAICIQAAAb35AgAAAAAAw/kC"
        "AAAAAAATG/8cQEIPAHsq+rWiAQAA/wAxX3edwaa2YlAkWwjoZ/Jkx6atfbXNQQgpOXrFoDkzWFvV"
        "hWVPsmyGmc4iHUUuNSF5plYuDUEGTq4pZ/tdagQ=",
        id="plain",
    ),
    # explicit compute_unit_limit of 0
    pytest.param(
        "gQEAAQ8AAABzXJS8OH2oLMfbQ+HN/5Her5o8xcnY5LPLrg1vhr0HfwACjDkWThLIg/NHmZAVYaf5"
        "aNeAhKlMUTGq2Uz8L4dZSpFBVElQAggBAAGitfjdrydr5F6R39Rg3dYAAAAAAAAAABAnAAAAAAAA"
        "AAAAAAAEAABsAXgU63JEbx3ka4+VPmYrZpTilqC7RBHCjKeGE72/qHpyLuz/Rf87ngEoGL/RUr5G"
        "24jgnGKSiQbc/qe7V6YM",
        id="zero",
    ),
    # contains a Compute Budget program instruction (an on-chain no-op)
    pytest.param(
        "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"
        "5lq1UET5u6HrdCanpVIJ",
        id="cb",
    ),
]


@pytest.mark.parametrize("encoded", MAINNET_V1_TRANSACTIONS)
def test_mainnet_v1_transactions_round_trip_and_verify(encoded: str) -> None:
    wire = base64.b64decode(encoded)
    transaction = VersionedTransaction.from_buffer(wire)
    message = transaction.message

    assert transaction.version == 1
    assert isinstance(message, MessageV1)
    assert transaction.verify_signatures()
    assert transaction.serialize() == wire

    # Signatures cover every byte before the trailing signature array.
    count = message.header.num_required_signatures
    payload = wire[: len(wire) - 64 * count]
    assert message.serialize() == payload
    for key, signature in zip(
        message.static_account_keys[:count], transaction.signatures, strict=True
    ):
        assert Signature(signature).verify(key, payload)

    tampered = bytearray(wire)
    tampered[8] ^= 1  # lifetime specifier
    assert not VersionedTransaction.from_buffer(bytes(tampered)).verify_signatures()


def test_v1_compile_sign_parse_round_trip_and_signing_payload() -> None:
    config = TransactionConfig(
        priority_fee=5_000,
        compute_unit_limit=20_000,
        loaded_accounts_data_size_limit=65_536,
        heap_size=65_536,
    )
    message = MessageV1.compile(
        PAYER.public_key,
        [_cosigned_instruction(), Instruction([], PROGRAM, b"y" * 1_500)],
        BLOCKHASH,
        config,
    )
    transaction = VersionedTransaction(message, [PAYER, COSIGNER])
    transaction.sign()
    wire = transaction.serialize()
    payload = message.serialize()

    assert len(wire) > 1_232
    assert wire == payload + b"".join(
        bytes(signer.sign_message(payload)) for signer in (PAYER, COSIGNER)
    )
    parsed = VersionedTransaction.from_buffer(wire)
    assert isinstance(parsed.message, MessageV1)
    assert parsed.message.config == config
    assert parsed.message.header == message.header
    assert parsed.message.account_keys == message.account_keys
    assert parsed.message.instructions == message.instructions
    assert parsed.message.recent_blockhash == BLOCKHASH
    assert parsed.verify_signatures()
    assert parsed.serialize() == wire
    for end in range(len(wire)):
        with pytest.raises(ValueError):
            VersionedTransaction.from_buffer(wire[:end])


def test_v1_rejects_duplicate_addresses() -> None:
    message = MessageV1(
        MessageHeader(1, 0, 0),
        [PAYER.public_key, PROGRAM, PROGRAM],
        [],
        BLOCKHASH,
        TransactionConfig(),
    )
    with pytest.raises(ValueError, match="duplicates"):
        message.serialize()


# --- Signature trust: independent review -------------------------------------


@pytest.mark.parametrize("buffered", [False, True])
def test_populate_snapshots_the_callers_message(buffered: bool) -> None:
    accounts = bytearray(b"\x00") if buffered else [0]
    message = Message(
        MessageHeader(1, 0, 1),
        [PAYER.public_key, PROGRAM],
        [CompiledInstruction(accounts, 1, b"x")],  # type: ignore[arg-type]
        BLOCKHASH,
    )
    transaction = Transaction.populate(message, [bytes(64)], [PAYER])
    message.account_keys[0] = OTHER.public_key
    accounts[0] = 1
    message.instructions.clear()
    transaction.sign()

    parsed = Transaction.from_buffer(transaction.serialize())
    assert parsed.verify_signatures()
    assert parsed.fee_payer == PAYER.public_key
    assert parsed.instructions[0].keys[0].public_key == PAYER.public_key


def test_v0_sign_after_replacing_the_message_is_a_value_error() -> None:
    transaction = _versioned([PAYER, COSIGNER])
    transaction.signatures = transaction.signatures[:1]
    with pytest.raises(ValueError, match="Signature count"):
        transaction.sign()
    with pytest.raises(ValueError, match="Signature count"):
        transaction.add_signature(PAYER.public_key, bytes(64))


def test_duplicate_required_signers_are_rejected() -> None:
    keys = [PAYER.public_key, PAYER.public_key]
    legacy = Message(MessageHeader(2, 0, 0), keys, [], BLOCKHASH)
    signatures = b"\x02" + b"x" * 64 + bytes(64)
    with pytest.raises(ValueError, match="duplicate"):
        Transaction.from_buffer(signatures + legacy.serialize())
    with pytest.raises(ValueError, match="duplicate"):
        MessageV0(MessageHeader(2, 0, 0), keys, [], BLOCKHASH, []).serialize()

    lenient = Transaction._from_buffer(
        signatures + legacy.serialize(), signers=[PAYER], sanitize=False
    )
    lenient.sign()
    assert lenient.verify_signatures()  # every position was signed
    with pytest.raises(ValueError, match="duplicate"):
        lenient.serialize()


def test_mutable_signature_buffers_cannot_poison_the_trust_cache() -> None:
    versioned = _versioned([])
    placeholder = bytearray(64)
    versioned.signatures[0] = placeholder  # type: ignore[call-overload]
    versioned.serialize(require_all_signatures=False)
    placeholder[0] = 1
    with pytest.raises(ValueError, match="invalid or incomplete"):
        versioned.serialize()

    legacy = _legacy([PAYER, COSIGNER])
    legacy.sign()
    buffer = bytearray(legacy.signatures[0].signature or b"")
    legacy.signatures[0].signature = buffer  # type: ignore[assignment]
    wire = legacy.serialize()
    buffer[0] ^= 1
    assert legacy.serialize() == wire


def test_all_zero_signature_counts_as_missing() -> None:
    transaction = _legacy([PAYER, COSIGNER])
    transaction.sign()
    transaction.signatures[1].signature = bytes(64)

    with pytest.raises(ValueError, match="missing"):
        transaction.serialize(verify_signatures=False)
    assert transaction.serialize(require_all_signatures=False)


@pytest.mark.parametrize(
    "instruction",
    [CompiledInstruction([], -1, b""), CompiledInstruction([-1], 1, b"")],
)
def test_populate_rejects_negative_indexes(instruction: CompiledInstruction) -> None:
    message = Message(
        MessageHeader(1, 0, 1), [PAYER.public_key, PROGRAM], [instruction], BLOCKHASH
    )
    with pytest.raises(ValueError, match="out of bounds"):
        Transaction.populate(message, [bytes(64)])


def test_zero_signer_transactions_are_rejected() -> None:
    with pytest.raises(ValueError, match="writable signer"):
        Transaction.from_buffer(bytes(38))
    with pytest.raises(ValueError, match="writable signer"):
        VersionedTransaction.from_buffer(b"\x00\x80" + bytes(38))


@pytest.mark.parametrize(
    ("parser", "raw"),
    [
        (Message, bytes(1_233)),
        (MessageV0, b"\x80" + bytes(1_232)),
        (MessageV0, memoryview(b"\x80" + bytes(1_232))),
        (MessageV1, bytearray(b"\x81" + bytes(4_096))),
    ],
)
def test_standalone_message_parsers_cap_their_input(
    parser: type[Message], raw: bytes
) -> None:
    with pytest.raises(ValueError, match="-byte limit"):
        parser.from_buffer(raw)


def test_conflicting_lookup_table_snapshots_are_rejected() -> None:
    instruction = Instruction(
        [
            AccountMeta(OTHER.public_key, False, True),
            AccountMeta(_key(0x33), False, False),
        ],
        PROGRAM,
    )
    first = AddressLookupTableAccount(_key(0x60), [OTHER.public_key])
    second = AddressLookupTableAccount(_key(0x60), [_key(0x33)])
    with pytest.raises(ValueError, match="different addresses"):
        MessageV0.compile(PAYER.public_key, [instruction], BLOCKHASH, [first, second])

    same = AddressLookupTableAccount(_key(0x60), [OTHER.public_key])
    message = MessageV0.compile(
        PAYER.public_key, [instruction], BLOCKHASH, [first, same]
    )
    assert len(message.address_table_lookups) == 1


@pytest.mark.parametrize("value", [64, 0, True])
def test_signature_inputs_reject_integers(value: int) -> None:
    with pytest.raises(TypeError):
        Signature(value)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _versioned([]).add_signature(PAYER.public_key, value)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _legacy([]).add_signature(PAYER.public_key, value)  # type: ignore[arg-type]
    versioned = _versioned([])
    with pytest.raises(TypeError):
        VersionedTransaction.populate(versioned.message, [value] * 2)  # type: ignore[list-item]
    with pytest.raises(TypeError):
        verify_signature(PAYER.public_key, value, b"x")  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["key_pair", "public_key", "private_key"])
def test_keypair_identity_is_read_only(name: str) -> None:
    keypair = Keypair.from_seed(b"\x01" * 32)
    with pytest.raises(AttributeError):
        setattr(keypair, name, getattr(OTHER, name))
    assert keypair == PAYER and hash(keypair) == hash(PAYER)
    assert pickle.loads(pickle.dumps(keypair)) == PAYER


@pytest.mark.parametrize(
    "value",
    [
        "secret/typo",
        "~secret/typo",
        "C:\\secret.json",
        "secret0OIl",
        "secret" * 2_000,
        '["secret"]',
        "[1, 2, secret",
        '{"secret": 1}',
        "[" * 5_000 + "secret",
    ],
)
def test_from_env_never_echoes_the_value(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVIEW_KEY", value)
    with pytest.raises(ValueError, match="REVIEW_KEY") as caught:
        Keypair.from_env("REVIEW_KEY")
    assert "secret" not in str(caught.value).replace("secret key", "")
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_from_env_accepts_every_documented_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    keypair_file = tmp_path / "id.json"
    keypair_file.write_text(PAYER.to_json(), encoding="utf-8")
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("[1, 2]", encoding="utf-8")

    for value in (str(keypair_file), PAYER.to_json(), PAYER.to_base58_string()):
        monkeypatch.setenv("REVIEW_KEY", value)
        assert Keypair.from_env("REVIEW_KEY") == PAYER
    monkeypatch.setenv("REVIEW_KEY", str(bad_file))
    with pytest.raises(ValueError, match="REVIEW_KEY") as caught:
        Keypair.from_env("REVIEW_KEY")
    assert "bad.json" not in str(caught.value)


@pytest.mark.parametrize("kind", ["legacy", "v0", "v1"])
@pytest.mark.parametrize("seed", range(40))
def test_default_serialize_never_emits_an_unverifiable_transaction(
    kind: str, seed: int
) -> None:
    """Any operation order: a full serialize() either raises or verifies."""
    rng = random.Random(f"{kind}-{seed}")
    keypairs = [PAYER, COSIGNER, OTHER]
    parser = Transaction if kind == "legacy" else VersionedTransaction
    config = TransactionConfig(compute_unit_limit=1, loaded_accounts_data_size_limit=1)

    def instruction() -> Instruction:
        metas = [
            AccountMeta(pair.public_key, rng.random() < 0.6, rng.random() < 0.5)
            for pair in rng.sample(keypairs, rng.randrange(3))
        ]
        return Instruction(metas, PROGRAM, bytearray(rng.randbytes(2)))  # type: ignore[arg-type]

    def message() -> Message:
        payer, items = rng.choice(keypairs).public_key, [instruction(), instruction()]
        if kind == "v0":
            return MessageV0.compile(payer, items, BLOCKHASH)
        if kind == "v1":
            return MessageV1.compile(payer, items, BLOCKHASH, config)
        built = Transaction(
            fee_payer=payer, recent_blockhash=BLOCKHASH, instructions=items
        )
        return Message.from_buffer(built.compile_transaction())

    def populate() -> Transaction | VersionedTransaction:
        source = message()
        count = source.header.num_required_signatures
        blanks = [rng.choice([bytes(64), b"\x05" * 64]) for _ in range(count)]
        populated = parser.populate(source, blanks)  # type: ignore[arg-type]
        populated.signers = rng.choices(keypairs, k=rng.randrange(4))
        if rng.random() < 0.5:
            mutate_message(source)
        return populated

    def mutate_message(target: Message) -> None:
        position = rng.randrange(len(target.account_keys))
        target.account_keys[position] = rng.choice(keypairs).public_key

    transaction = populate()
    for _ in range(60):
        action = rng.randrange(9)
        try:
            if action == 0:
                transaction = populate()
            elif action in (1, 2):
                transaction.signers = [
                    pair for pair in keypairs if rng.random() < 0.8
                ] + rng.choices(keypairs, k=rng.randrange(2))
                transaction.sign()
            elif action == 3:
                transaction.serialize(require_all_signatures=False)
            elif action == 4:
                signer = rng.choice(keypairs)
                payload = (
                    transaction.compile_transaction()
                    if isinstance(transaction, Transaction)
                    else transaction.message.serialize()
                )
                transaction.add_signature(
                    signer.public_key, signer.sign_message(payload)
                )
            elif action == 5 and transaction.signatures:
                position = rng.randrange(len(transaction.signatures))
                junk = rng.choice([bytearray(64), bytearray(b"\x07" * 64), bytes(64)])
                if isinstance(transaction, Transaction):
                    transaction.signatures[position].signature = junk  # type: ignore[assignment]
                else:
                    transaction.signatures[position] = junk  # type: ignore[call-overload]
                if isinstance(junk, bytearray):
                    transaction.serialize(require_all_signatures=False)
                    junk[0] ^= 1
            elif action == 6:
                if isinstance(transaction, Transaction):
                    item = rng.choice(transaction.instructions)
                    if isinstance(item.data, bytearray):
                        item.data[0] ^= 1
                    else:
                        transaction.instructions.append(instruction())
                else:
                    mutate_message(transaction.message)
            elif action == 7:
                if isinstance(transaction, Transaction):
                    transaction.fee_payer = rng.choice(keypairs).public_key
                    transaction.instructions[0] = instruction()
                else:
                    transaction.message = message()  # type: ignore[assignment]
            elif action == 8:
                rng.shuffle(transaction.signatures)
        except ValueError:
            pass

        try:
            wire = transaction.serialize()
        except ValueError:
            continue
        assert parser.from_buffer(wire).verify_signatures()

    # The success path must work too: a clean, fully signed transaction is emitted.
    source = message()
    required = source.account_keys[: source.header.num_required_signatures]
    transaction = parser.populate(source, [bytes(64)] * len(required))  # type: ignore[arg-type]
    transaction.signers = [pair for pair in keypairs if pair.public_key in required]
    transaction.sign()
    assert parser.from_buffer(transaction.serialize()).verify_signatures()


# --- Usability: errors that explain themselves -------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("bad!", ["'!'", "position 4", "32 to 44"]),
        ("0" * 32, ["'0'", "position 1", "0, O, I and l", "32 to 44"]),
        ("1" * 31 + "l", ["'l'", "position 32", "0, O, I and l"]),
        ("abc", ["expected 32 bytes, got 3", "32 to 44"]),
        ("", ["expected 32 bytes, got 0", "32 to 44"]),
        ("2" * 88, ["too long", "88 characters", "32 to 44"]),
    ],
)
def test_public_key_text_errors_say_what_is_wrong(
    text: str, expected: list[str]
) -> None:
    with pytest.raises(ValueError, match="^Invalid public key: ") as caught:
        PublicKey(text)
    message = str(caught.value)
    assert all(part in message for part in expected), message
    assert len(text) < 4 or text not in message


@pytest.mark.parametrize(
    "message",
    ["abc \u00e9", "abc \u00e9".encode(), bytearray(b"abc"), memoryview(b"x")],
)
def test_verify_accepts_every_message_type_that_sign_accepts(
    message: str | bytes,
) -> None:
    signature = PAYER.sign_message(message)
    assert signature.verify(PAYER.public_key, message)
    assert not signature.verify(PAYER.public_key, b"different")
    verify_signature(PAYER.public_key, bytes(signature), message)
    if isinstance(message, str):
        assert signature.verify(PAYER.public_key, message.encode("utf-8"))


@pytest.mark.parametrize("message", [5, None, [1, 2], PAYER.public_key])
def test_wrong_message_types_are_not_reported_as_bad_signatures(
    message: object,
) -> None:
    signature = PAYER.sign_message(b"x")
    with pytest.raises(TypeError, match="string or bytes"):
        PAYER.sign_message(message)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="string or bytes"):
        signature.verify(PAYER.public_key, message)  # type: ignore[arg-type]
    if message is not None:  # None selects this helper's default message
        with pytest.raises(TypeError, match="string or bytes"):
            verify_signature(PAYER.public_key, bytes(signature), message)  # type: ignore[arg-type]


def test_transaction_verify_rejects_non_bytes_signed_data() -> None:
    transaction = Transaction.from_buffer(SOLDERS_LEGACY_WIRE)
    for verify in (
        transaction.verify_signatures,
        transaction.verify_present_signatures,
    ):
        assert not verify(b"")
        with pytest.raises(TypeError, match="bytes-like"):
            verify("abc")  # type: ignore[arg-type]
