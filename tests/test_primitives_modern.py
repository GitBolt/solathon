from decimal import Decimal

import pytest
from nacl.exceptions import BadSignatureError

from solathon import PublicKey, Signature
from solathon.core.base58 import b58decode, b58encode, b58encode_str
from solathon.core.instructions import (
    create_account_allow_prefund,
    upgrade_nonce_account,
)
from solathon.utils import (
    MAX_LAMPORTS,
    lamport_to_sol,
    lamport_to_sol_decimal,
    sol_to_lamport,
    verify_signature,
)


def test_public_key_is_immutable_and_canonical() -> None:
    raw = bytes(range(32))
    key = PublicKey(raw)

    assert bytes(key) == raw
    assert str(key) == b58encode_str(raw)
    assert PublicKey(str(key)) == key
    assert PublicKey(int.from_bytes(raw, "big")) == key
    assert PublicKey.from_bytes(raw) == key
    assert PublicKey.from_string(str(key)) == key
    assert PublicKey.default() == PublicKey(bytes(32))
    assert b58decode(b58encode(raw)) == raw
    with pytest.raises(AttributeError):
        key.byte_value = bytes(32)  # type: ignore[misc]
    with pytest.raises(TypeError, match="boolean"):
        PublicKey(True)


def test_program_address_derivation_is_canonical() -> None:
    program = PublicKey(bytes(range(32, 64)))
    seeds = [b"vault", bytes(range(32))]

    address, bump = PublicKey.find_program_address(seeds, program)

    assert not address.is_on_curve()
    assert 0 <= bump <= 255
    assert PublicKey.create_program_address([*seeds, bytes([bump])], program) == address

    # Known Solana mainnet USDC ATA vector (deterministic protocol standard)
    owner = PublicKey("B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai")
    usdc = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
    token_prog = PublicKey("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
    ata_prog = PublicKey("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
    ata, ata_bump = PublicKey.find_program_address(
        [bytes(owner), bytes(token_prog), bytes(usdc)], ata_prog
    )
    assert not ata.is_on_curve()
    assert (
        PublicKey.create_program_address(
            [bytes(owner), bytes(token_prog), bytes(usdc), bytes([ata_bump])], ata_prog
        )
        == ata
    )


def test_program_address_rejects_oversized_seeds() -> None:
    program = PublicKey(bytes(32))
    with pytest.raises(ValueError, match="32 bytes"):
        PublicKey.find_program_address([bytes(33)], program)
    with pytest.raises(ValueError, match="at most 15 seeds"):
        PublicKey.find_program_address([b""] * 16, program)
    with pytest.raises(ValueError, match="valid address"):
        PublicKey.create_program_address([b"x"] * 16, program)
    with pytest.raises(ValueError, match="16 seeds"):
        PublicKey.create_program_address([b""] * 17, program)


def test_exact_lamport_conversions() -> None:
    assert sol_to_lamport(Decimal("1.000000001")) == 1_000_000_001
    assert sol_to_lamport("0.000000001") == 1
    assert lamport_to_sol_decimal(1_000_000_001) == Decimal("1.000000001")
    assert lamport_to_sol(1_000_000_001) == 1.000000001

    with pytest.raises(ValueError, match="fractional lamports"):
        sol_to_lamport("0.0000000001")
    with pytest.raises(ValueError, match="unsigned"):
        sol_to_lamport(-1)
    with pytest.raises(ValueError, match="unsigned"):
        lamport_to_sol_decimal(MAX_LAMPORTS + 1)


def test_verify_signature_and_signature_primitive() -> None:
    from nacl.signing import SigningKey

    signing_key = SigningKey(bytes(range(32)))
    public_key = PublicKey(bytes(signing_key.verify_key))
    message = b"solathon"
    raw_sig = signing_key.sign(message).signature
    sig = Signature.from_bytes(raw_sig)

    assert sig.verify(public_key, message)
    assert not sig.verify(public_key, b"different")
    assert Signature.from_string(str(sig)) == sig
    assert Signature.default() == Signature(bytes(64))

    verify_signature(str(public_key), raw_sig, message)
    with pytest.raises(BadSignatureError):
        verify_signature(str(public_key), raw_sig, b"different")


def test_new_system_instructions_canonical_layout() -> None:
    new_account = PublicKey(bytes([1]) * 32)
    payer = PublicKey(bytes([2]) * 32)
    owner = PublicKey(bytes([3]) * 32)

    upgrade = upgrade_nonce_account(new_account)
    assert upgrade.data == (12).to_bytes(4, "little")
    assert [(key.is_signer, key.is_writable) for key in upgrade.keys] == [(False, True)]

    prefund = create_account_allow_prefund(new_account, 5, 8, owner, payer)
    assert prefund.data == (13).to_bytes(4, "little") + (5).to_bytes(8, "little") + (
        8
    ).to_bytes(8, "little") + bytes(owner)
    assert [key.public_key for key in prefund.keys] == [new_account, payer]
