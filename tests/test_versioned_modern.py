from __future__ import annotations

import struct

import pytest

from solathon.core.base58 import b58encode_str
from solathon.core.compute_budget import set_compute_unit_limit
from solathon.core.instructions import AccountMeta, Instruction, transfer
from solathon.core.layouts import SYSTEM_PROGRAM_ID
from solathon.core.message import CompiledInstruction, MessageHeader
from solathon.keypair import Keypair
from solathon.publickey import PublicKey
from solathon.transaction import DEFAULT_SIGNATURE, Transaction
from solathon.versioned import (
    AddressLookupTableAccount,
    AddressLookupTableState,
    MessageAddressTableLookup,
    MessageV0,
    MessageV1,
    TransactionConfig,
    VersionedTransaction,
)

ZERO_HASH = b58encode_str(bytes(32))


def _v1_config() -> TransactionConfig:
    return TransactionConfig(
        priority_fee=1_000,
        compute_unit_limit=200_000,
        loaded_accounts_data_size_limit=64_000,
    )


def _alt_account_bytes(
    addresses: list[PublicKey],
    *,
    deactivation_slot: int = 0xFFFFFFFFFFFFFFFF,
    last_extended_slot: int = 0,
    last_extended_slot_start_index: int = 0,
    authority: PublicKey | None = None,
) -> bytes:
    header = struct.pack(
        "<IQQBB",
        1,
        deactivation_slot,
        last_extended_slot,
        last_extended_slot_start_index,
        1 if authority is not None else 0,
    )
    if authority is not None:
        header += bytes(authority)
    return header.ljust(56, b"\x00") + b"".join(bytes(addr) for addr in addresses)


def test_keypair_preserves_canonical_bytes_and_signatures() -> None:
    seed = bytes(range(32))
    keypair = Keypair(seed)

    assert Keypair.from_seed(seed).public_key == keypair.public_key
    assert Keypair.from_private_key(bytes(keypair)).public_key == keypair.public_key
    assert (
        Keypair.from_base58_string(keypair.to_base58_string()).public_key
        == keypair.public_key
    )
    assert len(bytes(keypair)) == 64
    assert keypair.secret() == seed
    assert len(keypair.sign(b"message").signature) == 64
    assert keypair.sign_message(b"message").verify(keypair.public_key, b"message")
    with pytest.raises(TypeError, match="bytes-like"):
        Keypair.from_seed(32)  # type: ignore[arg-type]


def test_address_lookup_table_decodes_real_account_state() -> None:
    table_key = PublicKey(bytes([9]) * 32)
    authority = Keypair(bytes(range(32))).public_key
    addresses = [PublicKey(bytes([10]) * 32), PublicKey(bytes([11]) * 32)]
    account_data = _alt_account_bytes(
        addresses,
        last_extended_slot=42,
        last_extended_slot_start_index=1,
        authority=authority,
    )

    table = AddressLookupTableAccount.from_account_data(table_key, account_data)
    state = AddressLookupTableState.deserialize(account_data)

    assert table.key == table_key
    assert tuple(table.addresses) == tuple(addresses)
    assert table == AddressLookupTableAccount.deserialize(table_key, account_data)
    assert state.is_active
    assert state.authority == authority
    assert state.last_extended_slot == 42
    assert state.last_extended_slot_start_index == 1

    with pytest.raises(ValueError, match="56-byte metadata"):
        AddressLookupTableAccount.from_account_data(table_key, bytes(55))
    with pytest.raises(ValueError, match="partial 32-byte address"):
        AddressLookupTableAccount.from_account_data(table_key, account_data + b"x")
    with pytest.raises(ValueError, match="Invalid address lookup table"):
        AddressLookupTableAccount.from_account_data(table_key, bytes(56))
    with pytest.raises(TypeError, match="bytes-like"):
        AddressLookupTableAccount.from_account_data(
            table_key,
            56,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="sequence of public keys"):
        AddressLookupTableAccount(table_key, bytes(32))  # type: ignore[arg-type]


def test_lookup_indexes_and_versioned_buffers_require_bytes_like_values() -> None:
    with pytest.raises(TypeError, match="indexes must be bytes-like"):
        MessageAddressTableLookup(
            PublicKey(bytes([9]) * 32),
            1,  # type: ignore[arg-type]
            b"",
        )
    with pytest.raises(TypeError, match="message buffer must be bytes-like"):
        MessageV0.from_buffer(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="transaction buffer must be bytes-like"):
        VersionedTransaction.from_buffer(1)  # type: ignore[arg-type]


def test_v0_alt_compile_sign_and_round_trip() -> None:
    payer = Keypair(bytes(range(32)))
    recipient = PublicKey(bytes([7]) * 32)
    table_key = PublicKey(bytes([8]) * 32)
    instruction = transfer(payer.public_key, recipient, 12_345)
    table = AddressLookupTableAccount(table_key, [recipient])

    message = MessageV0.compile(
        payer.public_key, [instruction], ZERO_HASH, lookup_tables=[table]
    )

    assert message.address_table_lookups[0].writable_indexes == b"\x00"
    assert message.address_table_lookups[0].readonly_indexes == b""
    recipient_index = message.instructions[0].accounts[1]
    assert recipient_index == len(message.static_account_keys)
    assert not message.is_account_signer(recipient_index)
    assert message.is_account_writable(recipient_index)

    transaction = VersionedTransaction(message, [payer])
    transaction.sign()
    wire = transaction.serialize()

    parsed = VersionedTransaction.from_buffer(wire)
    assert parsed.version == 0
    assert parsed.message.serialize() == message.serialize()
    assert parsed.verify_signatures()
    assert parsed.serialize() == wire


def test_v0_supports_partial_signing_then_external_signature() -> None:
    payer = Keypair(bytes(range(32)))
    cosigner = Keypair(bytes(range(1, 33)))
    instruction = Instruction(
        keys=[AccountMeta(cosigner.public_key, True, False)],
        program_id=SYSTEM_PROGRAM_ID,
        data=b"\x00",
    )
    message = MessageV0.compile(payer.public_key, [instruction], ZERO_HASH)
    transaction = VersionedTransaction(message, [payer])

    transaction.sign()
    partial_wire = transaction.serialize(require_all_signatures=False)
    assert len(partial_wire) > len(message.serialize())
    assert not transaction.verify_signatures()
    assert transaction.verify_present_signatures()

    cosigner_signature = cosigner.sign_message(message.serialize())
    transaction.add_signature(cosigner.public_key, cosigner_signature)

    assert transaction.verify_signatures()
    assert VersionedTransaction.from_buffer(transaction.serialize()).verify_signatures()


def test_v0_signature_verification_is_false_for_malformed_public_state() -> None:
    payer = Keypair(bytes(range(32)))
    message = MessageV0.compile(payer.public_key, [], ZERO_HASH)
    transaction = VersionedTransaction(message)
    transaction.signatures[0] = b"short"

    assert not transaction.verify_signatures()
    assert not transaction.verify_present_signatures()

    with pytest.raises(TypeError, match="legacy Message"):
        Transaction.populate(message, [bytes(64)])


def test_v0_enforces_the_udp_packet_limit() -> None:
    payer = Keypair(bytes(range(32)))
    instruction = Instruction([], SYSTEM_PROGRAM_ID, bytes(1_200))
    message = MessageV0.compile(payer.public_key, [instruction], ZERO_HASH)
    transaction = VersionedTransaction(message, [payer])
    transaction.sign()

    with pytest.raises(ValueError, match="1232-byte limit"):
        transaction.serialize()


def test_versioned_parsers_reject_structurally_invalid_wires() -> None:
    payer = Keypair(bytes(range(32)))

    # Construct raw v0 wire bytes with out-of-bounds program_id_index = 1 (only 1 key)
    bad_v0_wire = (
        b"\x80"
        + bytes([1, 0, 0])
        + b"\x01"
        + bytes(payer.public_key)
        + bytes(32)
        + b"\x01"
        + bytes([1, 0, 0])
        + b"\x00"
    )
    with pytest.raises(ValueError, match="Invalid MessageV0"):
        MessageV0.from_buffer(bad_v0_wire)

    # Construct raw v1 wire bytes with out-of-bounds program_id_index = 1 (only 1 key)
    cfg = _v1_config()
    bad_v1_wire = (
        b"\x81"
        + bytes([1, 0, 0])
        + struct.pack("<I", cfg.mask)
        + bytes(32)
        + bytes([1, 1])
        + bytes(payer.public_key)
        + cfg.serialize_values()
        + struct.pack("<BBH", 1, 0, 0)
    )
    with pytest.raises(ValueError, match="Invalid MessageV1"):
        MessageV1.from_buffer(bad_v1_wire)

    bad_v0_tx_wire = b"\x01" + DEFAULT_SIGNATURE + bad_v0_wire
    with pytest.raises(ValueError, match="Invalid versioned transaction"):
        VersionedTransaction.from_buffer(bad_v0_tx_wire)


def test_v1_compile_sign_and_parse_exact_simd0385_wire() -> None:
    payer = Keypair(bytes(range(32)))
    recipient = PublicKey(bytes([7]) * 32)
    instruction = transfer(payer.public_key, recipient, 42)
    config = TransactionConfig(
        priority_fee=1_000,
        compute_unit_limit=200_000,
        loaded_accounts_data_size_limit=64_000,
        heap_size=65_536,
    )

    message = MessageV1.compile(payer.public_key, [instruction], ZERO_HASH, config)
    msg_wire = message.serialize()

    # Exact SIMD-0385 golden vector verified against Agave 4.2
    expected_msg_hex = (
        "810100011f000000"
        + "00" * 32
        + "0103"
        + bytes(payer.public_key).hex()
        + bytes(recipient).hex()
        + bytes(SYSTEM_PROGRAM_ID).hex()
        + "e803000000000000"
        + "400d0300"
        + "00fa0000"
        + "00000100"
        + "02020c00"
        + "0001020000002a00000000000000"
    )
    assert msg_wire.hex() == expected_msg_hex

    transaction = VersionedTransaction(message, [payer])
    transaction.sign()
    wire = transaction.serialize()

    assert wire[0] == 0x81
    assert wire[: len(msg_wire)] == msg_wire
    assert len(wire) == len(msg_wire) + 64
    assert wire[-64:] == payer.sign(msg_wire).signature

    parsed = VersionedTransaction.from_buffer(wire)
    assert parsed.version == 1
    assert isinstance(parsed.message, MessageV1)
    assert parsed.message.config == config
    assert parsed.verify_signatures()
    assert parsed.serialize() == wire


@pytest.mark.parametrize(
    "config, field",
    [
        (
            TransactionConfig(loaded_accounts_data_size_limit=64_000),
            "compute_unit_limit",
        ),
        (
            TransactionConfig(
                compute_unit_limit=200_000,
                loaded_accounts_data_size_limit=0,
            ),
            "loaded_accounts_data_size_limit",
        ),
    ],
)
def test_v1_requires_explicit_positive_execution_limits(
    config: TransactionConfig, field: str
) -> None:
    payer = Keypair(bytes(range(32)))

    with pytest.raises(ValueError, match=field):
        MessageV1.compile(payer.public_key, [], ZERO_HASH, config)


def test_v1_rejects_lookup_tables_and_compute_budget_instructions() -> None:
    payer = Keypair(bytes(range(32)))
    table = AddressLookupTableAccount(PublicKey(bytes([9]) * 32), [])

    with pytest.raises(ValueError, match="does not support address lookup tables"):
        MessageV1.compile(
            payer.public_key,
            [],
            ZERO_HASH,
            _v1_config(),
            lookup_tables=[table],
        )

    with pytest.raises(ValueError, match="no-ops in MessageV1"):
        MessageV1.compile(
            payer.public_key,
            [set_compute_unit_limit(200_000)],
            ZERO_HASH,
            _v1_config(),
        )


def test_v1_enforces_its_4096_byte_transaction_limit() -> None:
    payer = Keypair(bytes(range(32)))
    instruction = Instruction([], SYSTEM_PROGRAM_ID, bytes(4_000))
    message = MessageV1.compile(
        payer.public_key, [instruction], ZERO_HASH, _v1_config()
    )
    transaction = VersionedTransaction(message, [payer])
    transaction.sign()

    with pytest.raises(ValueError, match="4096-byte limit"):
        transaction.serialize()


def test_compiled_instruction_direct_v0_construction() -> None:
    payer = Keypair(bytes(range(32)))
    msg = MessageV0(
        MessageHeader(1, 0, 1),
        [payer.public_key, SYSTEM_PROGRAM_ID],
        [CompiledInstruction(b"\x00", 1, b"\x01\x02")],
        ZERO_HASH,
        [],
    )
    assert MessageV0.from_buffer(msg.serialize()).serialize() == msg.serialize()
