from __future__ import annotations

import struct
from enum import IntEnum
from typing import Any

from ..publickey import PublicKey


class InstructionType(IntEnum):
    CREATE_ACCOUNT = 0
    ASSIGN = 1
    TRANSFER = 2
    CREATE_ACCOUNT_WITH_SEED = 3
    ADVANCE_NONCE_ACCOUNT = 4
    WITHDRAW_NONCE_ACCOUNT = 5
    INITIALIZE_NONCE_ACCOUNT = 6
    AUTHORIZE_NONCE_ACCOUNT = 7
    ALLOCATE = 8
    ALLOCATE_WITH_SEED = 9
    ASSIGN_WITH_SEED = 10
    TRANSFER_WITH_SEED = 11
    UPGRADE_NONCE_ACCOUNT = 12
    CREATE_ACCOUNT_ALLOW_PREFUND = 13


SYSTEM_PROGRAM_ID = PublicKey("11111111111111111111111111111111")
SYSVAR_RECENT_BLOCKHASHES_ID = PublicKey("SysvarRecentB1ockHashes11111111111111111111")
SYSVAR_RENT_ID = PublicKey("SysvarRent111111111111111111111111111111111")
SYSVAR_CLOCK_ID = PublicKey("SysvarC1ock11111111111111111111111111111111")
SYSVAR_STAKE_HISTORY_ID = PublicKey("SysvarStakeHistory1111111111111111111111111")
SYSVAR_INSTRUCTIONS_ID = PublicKey("Sysvar1nstructions1111111111111111111111111")
SYSVAR_SLOT_HASHES_ID = PublicKey("SysvarS1otHashes111111111111111111111111111")

_PACK_U32 = struct.Struct("<I").pack
_PACK_U64 = struct.Struct("<Q").pack
_PACK_U32_U64 = struct.Struct("<IQ").pack
_PACK_U32_U64_U64 = struct.Struct("<IQQ").pack

_U32_MAX = 0xFFFFFFFF
_U64_MAX = 0xFFFFFFFFFFFFFFFF


def encode_u32(value: int, field: str = "value") -> bytes:
    if type(value) is not int and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError(f"{field} must be an integer")
    if not 0 <= value <= _U32_MAX:
        raise ValueError(f"{field} must fit in an unsigned 32-bit integer")
    return _PACK_U32(value)


def encode_u64(value: int, field: str = "value") -> bytes:
    if type(value) is not int and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError(f"{field} must be an integer")
    if not 0 <= value <= _U64_MAX:
        raise ValueError(f"{field} must fit in an unsigned 64-bit integer")
    return _PACK_U64(value)


def encode_string(value: str, field: str = "value") -> bytes:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    encoded = value.encode("utf-8")
    return _PACK_U64(len(encoded)) + encoded


def encode_system_instruction(instruction: InstructionType, **values: Any) -> bytes:
    disc = int(instruction)

    if instruction == InstructionType.TRANSFER:
        lamports = values["lamports"]
        if type(lamports) is not int and (
            isinstance(lamports, bool) or not isinstance(lamports, int)
        ):
            raise TypeError("lamports must be an integer")
        if not 0 <= lamports <= _U64_MAX:
            raise ValueError("lamports must fit in an unsigned 64-bit integer")
        return _PACK_U32_U64(disc, lamports)

    if instruction in (
        InstructionType.CREATE_ACCOUNT,
        InstructionType.CREATE_ACCOUNT_ALLOW_PREFUND,
    ):
        lamports = values["lamports"]
        space = values["space"]
        encode_u64(lamports, "lamports")
        encode_u64(space, "space")
        return _PACK_U32_U64_U64(disc, lamports, space) + bytes(values["program_id"])

    if instruction == InstructionType.ASSIGN:
        return _PACK_U32(disc) + bytes(values["program_id"])

    if instruction == InstructionType.ALLOCATE:
        return _PACK_U32(disc) + encode_u64(values["space"], "space")

    if instruction == InstructionType.WITHDRAW_NONCE_ACCOUNT:
        return _PACK_U32(disc) + encode_u64(values["lamports"], "lamports")

    if instruction in (
        InstructionType.INITIALIZE_NONCE_ACCOUNT,
        InstructionType.AUTHORIZE_NONCE_ACCOUNT,
    ):
        return _PACK_U32(disc) + bytes(values["authorized"])

    if instruction in (
        InstructionType.ADVANCE_NONCE_ACCOUNT,
        InstructionType.UPGRADE_NONCE_ACCOUNT,
    ):
        return _PACK_U32(disc)

    if instruction == InstructionType.CREATE_ACCOUNT_WITH_SEED:
        return (
            _PACK_U32(disc)
            + bytes(values["base"])
            + encode_string(values["seed"], "seed")
            + encode_u64(values["lamports"], "lamports")
            + encode_u64(values["space"], "space")
            + bytes(values["program_id"])
        )

    if instruction == InstructionType.ALLOCATE_WITH_SEED:
        return (
            _PACK_U32(disc)
            + bytes(values["base"])
            + encode_string(values["seed"], "seed")
            + encode_u64(values["space"], "space")
            + bytes(values["program_id"])
        )

    if instruction == InstructionType.ASSIGN_WITH_SEED:
        return (
            _PACK_U32(disc)
            + bytes(values["base"])
            + encode_string(values["seed"], "seed")
            + bytes(values["program_id"])
        )

    if instruction == InstructionType.TRANSFER_WITH_SEED:
        return (
            _PACK_U32(disc)
            + encode_u64(values["lamports"], "lamports")
            + encode_string(values["from_seed"], "from_seed")
            + bytes(values["from_owner"])
        )

    return _PACK_U32(disc)
