"""Instruction builders and account decoder for the Solana Stake Program.

Builders pass the clock, rent and stake-history sysvars. Newer Rust builders omit
them, but only recent Stake Program releases accept that; this layout works on both.
"""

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

U64_MAX = (1 << 64) - 1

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


class StakeStateType(IntEnum):
    """Which kind of data a stake account holds."""

    UNINITIALIZED = 0
    INITIALIZED = 1
    STAKE = 2
    REWARDS_POOL = 3


@dataclass(frozen=True, slots=True)
class StakeMeta:
    """Rent reserve, authorities and lockup of an initialized stake account."""

    rent_exempt_reserve: int
    authorized: Authorized
    lockup: Lockup


@dataclass(frozen=True, slots=True)
class StakeDelegation:
    """Delegation of a stake account; ``deactivation_epoch`` is None while staked."""

    voter_pubkey: PublicKey
    stake: int
    activation_epoch: int
    deactivation_epoch: int | None


@dataclass(frozen=True, slots=True)
class StakeState:
    """Decoded stake account. Fields that the state does not hold are None."""

    state: StakeStateType
    meta: StakeMeta | None = None
    delegation: StakeDelegation | None = None
    credits_observed: int | None = None
    flags: int = 0


def _pk(value: PublicKeyLike) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def initialize_stake(
    stake_pubkey: PublicKeyLike,
    authorized: Authorized,
    lockup: Lockup | None = None,
) -> Instruction:
    """Build a Stake Program ``Initialize`` instruction (discriminant 0)."""
    lk = lockup or Lockup()
    if not -(1 << 63) <= lk.unix_timestamp < (1 << 63):
        raise ValueError("unix_timestamp must fit in a signed 64-bit integer")
    encode_u64(lk.epoch, "epoch")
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
    """Build a Stake Program ``Split`` instruction (discriminant 3).

    The destination must already exist: a rent-exempt, uninitialized account of
    ``STAKE_ACCOUNT_LENGTH`` (200) bytes owned by the Stake Program. Use
    :func:`create_split_stake_account` to create it in the same transaction.

    Args:
        stake_pubkey: Stake account to split.
        authorized_staker: Staker of ``stake_pubkey``, which signs.
        split_stake_pubkey: Existing destination account.
        lamports: Lamports to move out of ``stake_pubkey``.

    Example:
        ix = split_stake(stake, staker, new_stake, 1_000_000_000)
    """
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


def create_split_stake_account(
    from_pubkey: PublicKeyLike,
    stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
    split_stake_pubkey: PublicKeyLike,
    lamports: int,
    rent_exempt_reserve: int,
) -> list[Instruction]:
    """Return ``[create_account, split_stake]`` to split into a new stake account.

    Args:
        from_pubkey: Signer funding the new account's rent.
        stake_pubkey: Stake account to split.
        authorized_staker: Staker of ``stake_pubkey``, which signs.
        split_stake_pubkey: New account's keypair address, which signs.
        lamports: Lamports to move out of ``stake_pubkey``.
        rent_exempt_reserve: Rent-exempt minimum for ``STAKE_ACCOUNT_LENGTH`` bytes.

    Example:
        rent = client.get_minimum_balance_for_rent_exemption(STAKE_ACCOUNT_LENGTH)
        instructions = create_split_stake_account(
            payer, stake, staker, new_stake, 1_000_000_000, rent
        )
    """
    return [
        create_account(
            from_public_key=_pk(from_pubkey),
            new_account_public_key=_pk(split_stake_pubkey),
            lamports=rent_exempt_reserve,
            space=STAKE_ACCOUNT_LENGTH,
            program_id=STAKE_PROGRAM_ID,
        ),
        split_stake(stake_pubkey, authorized_staker, split_stake_pubkey, lamports),
    ]


def initialize_stake_checked(
    stake_pubkey: PublicKeyLike,
    authorized: Authorized,
) -> Instruction:
    """Build Stake ``InitializeChecked``, where the withdrawer must sign.

    Args:
        stake_pubkey: Uninitialized stake account.
        authorized: Staker and withdrawer to set. No lockup is applied.

    Example:
        ix = initialize_stake_checked(stake, Authorized(staker, withdrawer))
    """
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(SYSVAR_RENT_ID, is_signer=False, is_writable=False),
            AccountMeta(authorized.staker, is_signer=False, is_writable=False),
            AccountMeta(authorized.withdrawer, is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(9),
    )


def create_stake_account_checked(
    from_pubkey: PublicKeyLike,
    stake_pubkey: PublicKeyLike,
    authorized: Authorized,
    lamports: int,
) -> list[Instruction]:
    """Return ``[create_account, initialize_stake_checked]`` for a new account.

    Args:
        from_pubkey: Signer funding the account.
        stake_pubkey: New account's keypair address, which signs.
        authorized: Staker and withdrawer; the withdrawer signs.
        lamports: Balance to fund, covering rent and the stake.

    Example:
        instructions = create_stake_account_checked(
            payer, stake, Authorized(payer, payer), 2_000_000_000
        )
    """
    return [
        create_account(
            from_public_key=_pk(from_pubkey),
            new_account_public_key=_pk(stake_pubkey),
            lamports=lamports,
            space=STAKE_ACCOUNT_LENGTH,
            program_id=STAKE_PROGRAM_ID,
        ),
        initialize_stake_checked(stake_pubkey, authorized),
    ]


def authorize_stake_checked(
    stake_pubkey: PublicKeyLike,
    authorized_pubkey: PublicKeyLike,
    new_authorized_pubkey: PublicKeyLike,
    stake_authorize: StakeAuthorize,
    custodian_pubkey: PublicKeyLike | None = None,
) -> Instruction:
    """Build Stake ``AuthorizeChecked``, where the new authority must sign.

    Args:
        stake_pubkey: Stake account to change.
        authorized_pubkey: Current authority, which signs.
        new_authorized_pubkey: Replacement authority, which signs.
        stake_authorize: Which authority to replace.
        custodian_pubkey: Lockup custodian, needed to change the withdrawer
            while a lockup is in force.

    Example:
        ix = authorize_stake_checked(stake, old, new, StakeAuthorize.STAKER)
    """
    keys = [
        AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
        AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
        AccountMeta(_pk(authorized_pubkey), is_signer=True, is_writable=False),
        AccountMeta(_pk(new_authorized_pubkey), is_signer=True, is_writable=False),
        *_optional_signer(custodian_pubkey),
    ]
    return Instruction(
        keys=keys,
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(10) + _PACK_U32(StakeAuthorize(stake_authorize)),
    )


def authorize_stake_with_seed(
    stake_pubkey: PublicKeyLike,
    authority_base: PublicKeyLike,
    authority_seed: str,
    authority_owner: PublicKeyLike,
    new_authorized_pubkey: PublicKeyLike,
    stake_authorize: StakeAuthorize,
    custodian_pubkey: PublicKeyLike | None = None,
) -> Instruction:
    """Build Stake ``AuthorizeWithSeed`` for an authority derived from a seed.

    Args:
        stake_pubkey: Stake account to change.
        authority_base: Base key of the current authority, which signs.
        authority_seed: Seed of the current authority, at most 32 UTF-8 bytes.
        authority_owner: Program the current authority address was derived with.
        new_authorized_pubkey: Replacement authority.
        stake_authorize: Which authority to replace.
        custodian_pubkey: Lockup custodian, needed to change the withdrawer
            while a lockup is in force.

    Example:
        ix = authorize_stake_with_seed(
            stake, base, "stake", SYSTEM_PROGRAM_ID, new, StakeAuthorize.STAKER
        )
    """
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(authority_base), is_signer=True, is_writable=False),
            AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
            *_optional_signer(custodian_pubkey),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(8)
        + _pk(new_authorized_pubkey)._bytes
        + _seed_args(stake_authorize, authority_seed, authority_owner),
    )


def authorize_stake_checked_with_seed(
    stake_pubkey: PublicKeyLike,
    authority_base: PublicKeyLike,
    authority_seed: str,
    authority_owner: PublicKeyLike,
    new_authorized_pubkey: PublicKeyLike,
    stake_authorize: StakeAuthorize,
    custodian_pubkey: PublicKeyLike | None = None,
) -> Instruction:
    """Build Stake ``AuthorizeCheckedWithSeed``; the new authority must sign too.

    Args:
        stake_pubkey: Stake account to change.
        authority_base: Base key of the current authority, which signs.
        authority_seed: Seed of the current authority, at most 32 UTF-8 bytes.
        authority_owner: Program the current authority address was derived with.
        new_authorized_pubkey: Replacement authority, which signs.
        stake_authorize: Which authority to replace.
        custodian_pubkey: Lockup custodian, needed to change the withdrawer
            while a lockup is in force.

    Example:
        ix = authorize_stake_checked_with_seed(
            stake, base, "stake", SYSTEM_PROGRAM_ID, new, StakeAuthorize.STAKER
        )
    """
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(authority_base), is_signer=True, is_writable=False),
            AccountMeta(SYSVAR_CLOCK_ID, is_signer=False, is_writable=False),
            AccountMeta(_pk(new_authorized_pubkey), is_signer=True, is_writable=False),
            *_optional_signer(custodian_pubkey),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(11)
        + _seed_args(stake_authorize, authority_seed, authority_owner),
    )


def set_stake_lockup(
    stake_pubkey: PublicKeyLike,
    custodian_pubkey: PublicKeyLike,
    *,
    unix_timestamp: int | None = None,
    epoch: int | None = None,
    new_custodian: PublicKeyLike | None = None,
) -> Instruction:
    """Build Stake ``SetLockup``; fields left as None keep their value.

    Args:
        stake_pubkey: Stake account to change.
        custodian_pubkey: Signer: the custodian while a lockup is in force,
            otherwise the withdrawer.
        unix_timestamp: Time before which withdrawals are locked.
        epoch: Epoch before which withdrawals are locked.
        new_custodian: Replacement custodian.

    Example:
        ix = set_stake_lockup(stake, custodian, epoch=800)
    """
    custodian = (
        b"\x00" if new_custodian is None else b"\x01" + _pk(new_custodian)._bytes
    )
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(custodian_pubkey), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(6) + _lockup_args(unix_timestamp, epoch) + custodian,
    )


def set_stake_lockup_checked(
    stake_pubkey: PublicKeyLike,
    custodian_pubkey: PublicKeyLike,
    *,
    unix_timestamp: int | None = None,
    epoch: int | None = None,
    new_custodian: PublicKeyLike | None = None,
) -> Instruction:
    """Build Stake ``SetLockupChecked``, where a new custodian must sign.

    Args:
        stake_pubkey: Stake account to change.
        custodian_pubkey: Signer: the custodian while a lockup is in force,
            otherwise the withdrawer.
        unix_timestamp: Time before which withdrawals are locked.
        epoch: Epoch before which withdrawals are locked.
        new_custodian: Replacement custodian, which signs.

    Example:
        ix = set_stake_lockup_checked(stake, custodian, new_custodian=other)
    """
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(_pk(custodian_pubkey), is_signer=True, is_writable=False),
            *_optional_signer(new_custodian),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(12) + _lockup_args(unix_timestamp, epoch),
    )


def get_stake_minimum_delegation() -> Instruction:
    """Build Stake ``GetMinimumDelegation``, which returns a little-endian u64.

    Simulate the transaction and read ``returnData``; nothing is written.

    Example:
        ix = get_stake_minimum_delegation()
    """
    return Instruction(keys=[], program_id=STAKE_PROGRAM_ID, data=_PACK_U32(13))


def deactivate_delinquent_stake(
    stake_pubkey: PublicKeyLike,
    delinquent_vote_pubkey: PublicKeyLike,
    reference_vote_pubkey: PublicKeyLike,
) -> Instruction:
    """Build Stake ``DeactivateDelinquent``, which needs no stake authority.

    Args:
        stake_pubkey: Stake delegated to the delinquent validator.
        delinquent_vote_pubkey: Vote account that has not voted for 5 epochs.
        reference_vote_pubkey: Vote account that voted in each of those epochs.

    Example:
        ix = deactivate_delinquent_stake(stake, delinquent_vote, healthy_vote)
    """
    return Instruction(
        keys=[
            AccountMeta(_pk(stake_pubkey), is_signer=False, is_writable=True),
            AccountMeta(
                _pk(delinquent_vote_pubkey), is_signer=False, is_writable=False
            ),
            AccountMeta(_pk(reference_vote_pubkey), is_signer=False, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(14),
    )


def move_stake(
    source_stake_pubkey: PublicKeyLike,
    destination_stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
    lamports: int,
) -> Instruction:
    """Build Stake ``MoveStake`` to move active stake between two accounts.

    Args:
        source_stake_pubkey: Fully active stake account.
        destination_stake_pubkey: Active account with the same vote account, or
            an inactive one, with matching authorities and lockup.
        authorized_staker: Staker of both accounts, which signs.
        lamports: Delegated lamports to move.

    Example:
        ix = move_stake(source, destination, staker, 1_000_000_000)
    """
    return _move_instruction(
        16,
        source_stake_pubkey,
        destination_stake_pubkey,
        authorized_staker,
        lamports,
    )


def move_stake_lamports(
    source_stake_pubkey: PublicKeyLike,
    destination_stake_pubkey: PublicKeyLike,
    authorized_staker: PublicKeyLike,
    lamports: int,
) -> Instruction:
    """Build Stake ``MoveLamports`` to move undelegated lamports between accounts.

    Args:
        source_stake_pubkey: Active or inactive stake account with excess lamports.
        destination_stake_pubkey: Stake account with matching authorities and lockup.
        authorized_staker: Staker of both accounts, which signs.
        lamports: Lamports to move, beyond the source's rent and delegation.

    Example:
        ix = move_stake_lamports(source, destination, staker, 5_000)
    """
    return _move_instruction(
        17,
        source_stake_pubkey,
        destination_stake_pubkey,
        authorized_staker,
        lamports,
    )


def parse_stake_state(data: bytes | bytearray | memoryview) -> StakeState:
    """Decode the data of a stake account.

    Args:
        data: The 200 bytes stored in an account owned by the Stake Program.

    Example:
        state = parse_stake_state(account_data)
        if state.delegation:
            print(state.delegation.voter_pubkey, state.delegation.stake)
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("Stake account data must be bytes-like")
    raw = bytes(data)
    if len(raw) != STAKE_ACCOUNT_LENGTH:
        raise ValueError(
            f"Stake account data must contain exactly {STAKE_ACCOUNT_LENGTH} bytes"
        )
    state = StakeStateType(int.from_bytes(raw[:4], "little"))
    if state not in (StakeStateType.INITIALIZED, StakeStateType.STAKE):
        return StakeState(state)
    timestamp, epoch = struct.unpack_from("<qQ", raw, 76)
    meta = StakeMeta(
        rent_exempt_reserve=int.from_bytes(raw[4:12], "little"),
        authorized=Authorized(
            PublicKey._from_trusted_bytes(raw[12:44]),
            PublicKey._from_trusted_bytes(raw[44:76]),
        ),
        lockup=Lockup(timestamp, epoch, PublicKey._from_trusted_bytes(raw[92:124])),
    )
    if state is StakeStateType.INITIALIZED:
        return StakeState(state, meta)
    stake, activation, deactivation = struct.unpack_from("<QQQ", raw, 156)
    return StakeState(
        state,
        meta,
        StakeDelegation(
            voter_pubkey=PublicKey._from_trusted_bytes(raw[124:156]),
            stake=stake,
            activation_epoch=activation,
            deactivation_epoch=None if deactivation == U64_MAX else deactivation,
        ),
        credits_observed=int.from_bytes(raw[188:196], "little"),
        flags=raw[196],
    )


def _optional_signer(value: PublicKeyLike | None) -> list[AccountMeta]:
    if value is None:
        return []
    return [AccountMeta(_pk(value), is_signer=True, is_writable=False)]


def _lockup_args(unix_timestamp: int | None, epoch: int | None) -> bytes:
    data = b"\x00"
    if unix_timestamp is not None:
        if not -(1 << 63) <= unix_timestamp < (1 << 63):
            raise ValueError("unix_timestamp must fit in a signed 64-bit integer")
        data = b"\x01" + unix_timestamp.to_bytes(8, "little", signed=True)
    return data + (b"\x00" if epoch is None else b"\x01" + encode_u64(epoch, "epoch"))


def _seed_args(
    stake_authorize: StakeAuthorize, seed: str, owner: PublicKeyLike
) -> bytes:
    encoded = seed.encode("utf-8")
    if len(encoded) > 32:
        raise ValueError("authority_seed must not exceed 32 UTF-8 bytes")
    return (
        _PACK_U32(StakeAuthorize(stake_authorize))
        + len(encoded).to_bytes(8, "little")
        + encoded
        + _pk(owner)._bytes
    )


def _move_instruction(
    discriminant: int,
    source: PublicKeyLike,
    destination: PublicKeyLike,
    staker: PublicKeyLike,
    lamports: int,
) -> Instruction:
    return Instruction(
        keys=[
            AccountMeta(_pk(source), is_signer=False, is_writable=True),
            AccountMeta(_pk(destination), is_signer=False, is_writable=True),
            AccountMeta(_pk(staker), is_signer=True, is_writable=False),
        ],
        program_id=STAKE_PROGRAM_ID,
        data=_PACK_U32(discriminant) + encode_u64(lamports, "lamports"),
    )
