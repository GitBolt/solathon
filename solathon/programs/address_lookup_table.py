"""Pure-Python instruction builders for the Solana Address Lookup Table (ALT) Program."""

from __future__ import annotations

import struct
from collections.abc import Sequence

from ..core.instructions import AccountMeta, Instruction
from ..core.layouts import SYSTEM_PROGRAM_ID, encode_u64
from ..publickey import PublicKey, PublicKeyLike

ADDRESS_LOOKUP_TABLE_PROGRAM_ID = PublicKey(
    "AddressLookupTab1e1111111111111111111111111"
)

_PACK_CREATE = struct.Struct("<IQB").pack
_PACK_DISC = struct.Struct("<I").pack
_PACK_EXTEND = struct.Struct("<IQ").pack


def _pk(value: PublicKeyLike) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def derive_lookup_table_address(
    authority: PublicKeyLike,
    recent_slot: int,
) -> tuple[PublicKey, int]:
    """Derive the canonical PDA and bump seed for a new Address Lookup Table."""
    authority_key = _pk(authority)
    slot_bytes = encode_u64(recent_slot, "recent_slot")
    return PublicKey.find_program_address(
        [authority_key._bytes, slot_bytes],
        ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
    )


def create_lookup_table(
    authority: PublicKeyLike,
    payer: PublicKeyLike,
    recent_slot: int,
) -> tuple[Instruction, PublicKey]:
    """Build a ``CreateLookupTable`` instruction and return ``(instruction, table_pubkey)``."""
    authority_key = _pk(authority)
    payer_key = _pk(payer)
    table_pubkey, bump_seed = derive_lookup_table_address(authority_key, recent_slot)

    instruction = Instruction(
        keys=[
            AccountMeta(table_pubkey, is_signer=False, is_writable=True),
            AccountMeta(authority_key, is_signer=True, is_writable=False),
            AccountMeta(payer_key, is_signer=True, is_writable=True),
            AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
        ],
        program_id=ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        data=_PACK_CREATE(0, recent_slot, bump_seed),
    )
    return instruction, table_pubkey


def freeze_lookup_table(
    lookup_table: PublicKeyLike,
    authority: PublicKeyLike,
) -> Instruction:
    """Build a ``FreezeLookupTable`` instruction (makes the table permanently immutable)."""
    return Instruction(
        keys=[
            AccountMeta(_pk(lookup_table), is_signer=False, is_writable=True),
            AccountMeta(_pk(authority), is_signer=True, is_writable=False),
        ],
        program_id=ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        data=_PACK_DISC(1),
    )


def extend_lookup_table(
    lookup_table: PublicKeyLike,
    authority: PublicKeyLike,
    new_addresses: Sequence[PublicKeyLike],
    payer: PublicKeyLike | None = None,
) -> Instruction:
    """Build an ``ExtendLookupTable`` instruction appending ``new_addresses``.

    Pass ``payer`` whenever the table needs extra lamports to cover rent for
    the newly added addresses (required for active/non-prefunded tables).
    """
    addresses = [_pk(addr) for addr in new_addresses]
    if not addresses:
        raise ValueError("new_addresses cannot be empty")
    if len(addresses) > 256:
        raise ValueError("Cannot extend a lookup table with more than 256 addresses")

    keys = [
        AccountMeta(_pk(lookup_table), is_signer=False, is_writable=True),
        AccountMeta(_pk(authority), is_signer=True, is_writable=False),
    ]
    if payer is not None:
        keys.append(AccountMeta(_pk(payer), is_signer=True, is_writable=True))
        keys.append(AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False))

    data = bytearray(_PACK_EXTEND(2, len(addresses)))
    for addr in addresses:
        data.extend(addr._bytes)

    return Instruction(
        keys=keys,
        program_id=ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        data=bytes(data),
    )


def deactivate_lookup_table(
    lookup_table: PublicKeyLike,
    authority: PublicKeyLike,
) -> Instruction:
    """Build a ``DeactivateLookupTable`` instruction starting the cooldown period."""
    return Instruction(
        keys=[
            AccountMeta(_pk(lookup_table), is_signer=False, is_writable=True),
            AccountMeta(_pk(authority), is_signer=True, is_writable=False),
        ],
        program_id=ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        data=_PACK_DISC(3),
    )


def close_lookup_table(
    lookup_table: PublicKeyLike,
    authority: PublicKeyLike,
    recipient: PublicKeyLike,
) -> Instruction:
    """Build a ``CloseLookupTable`` instruction to reclaim rent after deactivation."""
    return Instruction(
        keys=[
            AccountMeta(_pk(lookup_table), is_signer=False, is_writable=True),
            AccountMeta(_pk(authority), is_signer=True, is_writable=False),
            AccountMeta(_pk(recipient), is_signer=False, is_writable=True),
        ],
        program_id=ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
        data=_PACK_DISC(4),
    )
