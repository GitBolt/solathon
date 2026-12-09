"""Pure-Python instruction builders for the native Solana Stake Program."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum

from ..core.instructions import AccountMeta, Instruction, create_account
from ..core.layouts import (
    SYSTEM_PROGRAM_ID,
    SYSVAR_CLOCK_ID,
    SYSVAR_RENT_ID,
    SYSVAR_STAKE_HISTORY_ID,
    encode_u64,
)
from ..publickey import PublicKey, PublicKeyLike

STAKE_PROGRAM_ID = PublicKey("Stake11111111111111111111111111111111111111")
STAKE_CONFIG_ID = PublicKey("StakeConfig11111111111111111111111111111111")
STAKE_ACCOUNT_LENGTH = 200

_PACK_U32 = struct.Struct("<I").pack
_PACK_LOCKUP = struct.Struct("<qQ").pack


class StakeAuthorize(IntEnum):
    STAKER = 0
    WITHDRAWER = 1


@dataclass(frozen=True, slots=True)
class Authorized:
    staker: PublicKey
    withdrawer: PublicKey

    def __post_init__(self) -> None:
        if not isinstance(self.staker, PublicKey):
            object.__setattr__(self, "staker", PublicKey(self.staker))
        if not isinstance(self.withdrawer, PublicKey):
            object.__setattr__(self, "withdrawer", PublicKey(self.withdrawer))


@dataclass(frozen=True, slots=True)
class Lockup:
    unix_timestamp: int = 0
    epoch: int = 0
    custodian: PublicKey = SYSTEM_PROGRAM_ID

    def __post_init__(self) -> None:
        if not isinstance(self.custodian, PublicKey):
            object.__setattr__(self, "custodian", PublicKey(self.custodian))


def _pk(value: PublicKeyLike) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def initialize_stake(
    stake_pubkey: PublicKeyLike,
    authorized: Authorized,
    lockup: Lockup | None = None,
) -> Instruction:
    """Build a Stake Program ``Initialize`` instruction (discriminant 0)."""
    lk = lockup or Lockup()
    data = (
        _PACK_U32(0)
        + authorized.staker._bytes
        + authorized.withdrawer._bytes
        + _PACK_LOCKUP(lk.unix_timestamp, lk.epoch)
        + lk.custodian._bytes
    )
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(SYSVAR_RENT_ID, is_signer=False, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=data,
    )


def create_stake_account(
    from_pubkey: PublicKeyLike,
    stake_pubkey: PublicKeyLike,
    authorized: Authorized,
    lamports: int,
    lockup: Lockup | None = None,
) -> list[Instruction]:
    """Return ``[create_account, initialize_stake]`` for a new stake account."""
    return [
        create_account(
            from_public_key=_pk(from_pubkey),
            new_account_public_key=_pk(stake_pubkey),
            lamports=lamports,
            space=STAKE_ACCOUNT_LENGTH,
            program_id=STAKE_PROGRAM_ID,
        ),
        initialize_stake(stake_pubkey, authorized, lockup),
    ]


def authorize_stake(
    stake_pubkey: PublicKeyLike,
    authorized_pubkey: PublicKeyLike,
    new_authorized_pubkey: PublicKeyLike,
    stake_authorize: StakeAuthorize,
    custodian_pubkey: PublicKeyLike | None = None,
) -> Instruction:
    """Build a Stake Program ``Authorize`` instruction (discriminant 1)."""
    keys = [
        AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
        AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
        AccountMeta(_pk(authorized_pubkey), is_signer=True, is_writable=False),
    ]
    if custodian_pubkey is not None:
        keys.append(
            AccountMeta(_pk(custodian_pubkey), is_signer=True, is_writable=False)
        )
    data = (
        _PACK_U32(1)
        + _pk(new_authorized_pubkey)._bytes
        + _PACK_U32(int(stake_authorize))
    )
    return Instruction(keys=keys, program_id=STAKE_PROGRAM_ID, data=data)


def delegate_stake(
    stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
    vote_pubkey: PublicKeyLike,
) -> Instruction:
    """Build a Stake Program ``DelegateStake`` instruction (discriminant 2)."""
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(vote_pubkey), is_signer=False, is_writable=False),
            AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
            AccountMeta(SYSVAR_STAKE_HISTORY_ID, is_signer=False, is_writable=False),
            AccountMeta(STAKE_CONFIG_ID, is_signer=False, is_writable=False),
            AccountMeta(_pk(authorized_staker), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(2),
    )


def split_stake(
    stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
    split_stake_pubkey: PublicKeyLike,
    lamports: int,
) -> Instruction:
    """Build a Stake Program ``Split`` instruction (discriminant 3)."""
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(split_stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(authorized_staker), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(3) + encode_u64(lamports, "lamports"),
    )


def withdraw_stake(
    stake_pubkey: PublicKeyLike,
    authorized_withdrawer: PublicKeyLike,
    to_pubkey: PublicKeyLike,
    lamports: int,
    custodian_pubkey: PublicKeyLike | None = None,
) -> Instruction:
    """Build a Stake Program ``Withdraw`` instruction (discriminant 4)."""
    keys = [
        AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
        AccountMeta(_pk(to_pubkey), is_signer=False, is_writable=True),
        AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
        AccountMeta(SYSVAR_STAKE_HISTORY_ID, is_signer=False, is_writable=False),
        AccountMeta(_pk(authorized_withdrawer), is_signer=True, is_writable=False),
    ]
    if custodian_pubkey is not None:
        keys.append(
            AccountMeta(_pk(custodian_pubkey), is_signer=True, is_writable=False)
        )
    return Instruction(
        keys=keys,
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(4) + encode_u64(lamports, "lamports"),
    )


def deactivate_stake(
    stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
) -> Instruction:
    """Build a Stake Program ``Deactivate`` instruction (discriminant 5)."""
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
            AccountMeta(_pk(authorized_staker), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(5),
    )


def merge_stake(
    destination_stake_pubkey: PublicKeyLike,
    source_stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
) -> Instruction:
    """Build a Stake Program ``Merge`` instruction (discriminant 7)."""
    return Instruction(
        keys=[
            AccountMeta(
                _pk(destination_stake_pubkey), is_signer=False, is_writable=True
            ),
            AccountMeta(_pk(source_stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
            AccountMeta(SYSVAR_STAKE_HISTORY_ID, is_signer=False, is_writable=False),
            AccountMeta(_pk(authorized_staker), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(7),
    )
