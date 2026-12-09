"""Complete pure-Python SPL Token and Token-2022 (Token Extensions) SDK.

Supports both the classic SPL Token program and Token-2022, including:
- Program-aware Associated Token Account (ATA) derivation, creation, and nested recovery
- All core SPL Token / Token-2022 instructions (mint, account, multisig, transfer, approve,
  revoke, set_authority, mint_to, burn, close, freeze, thaw, sync_native)
- Token-2022 extension space calculation (``get_mint_len`` / ``get_account_len``)
- Token-2022 extension instructions (TransferFee, MintCloseAuthority, DefaultAccountState,
  ImmutableOwner, MemoTransfer, NonTransferable, PermanentDelegate, InterestBearing,
  CpiGuard, TransferHook, MetadataPointer, TokenMetadata, Pausable)
- Mint/Account state parsers plus structured & opaque TLV extension decoding
- Fail-closed safety checks on generic ``transfer_checked`` for fee/hook/non-transferable mints
"""

from __future__ import annotations

import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from enum import IntEnum

from .borsh import BorshReader, BorshWriter, spl_discriminator
from .core.instructions import AccountMeta, Instruction
from .core.layouts import SYSTEM_PROGRAM_ID, SYSVAR_RENT_ID
from .publickey import PublicKey, PublicKeyLike

TOKEN_PROGRAM_ID = PublicKey("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN_2022_PROGRAM_ID = PublicKey("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
ASSOCIATED_TOKEN_PROGRAM_ID = PublicKey("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
NATIVE_MINT = PublicKey("So11111111111111111111111111111111111111112")
NATIVE_MINT_2022 = PublicKey("9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP")
TOKEN_PROGRAM_IDS = frozenset({TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID})

MINT_BASE_SIZE = 82
TOKEN_ACCOUNT_BASE_SIZE = 165
MULTISIG_SIZE = 355
TOKEN_2022_ACCOUNT_TYPE_OFFSET = TOKEN_ACCOUNT_BASE_SIZE
TOKEN_2022_TLV_OFFSET = TOKEN_2022_ACCOUNT_TYPE_OFFSET + 1
MAX_SIGNERS = 11
U64_MAX = 2**64 - 1
U16_MAX = 2**16 - 1
MAX_FEE_BASIS_POINTS = 10_000

_ZERO_PUBKEY_BYTES = bytes(32)
_PACK_U64 = struct.Struct("<Q").pack
_PACK_U16 = struct.Struct("<H").pack
_PACK_I16 = struct.Struct("<h").pack

# Token-2022 fixed extension body lengths (excluding the 4-byte TLV header)
_EXTENSION_FIXED_LENGTHS: dict[int, int] = {
    1: 108,  # TRANSFER_FEE_CONFIG
    2: 8,  # TRANSFER_FEE_AMOUNT
    3: 32,  # MINT_CLOSE_AUTHORITY
    4: 65,  # CONFIDENTIAL_TRANSFER_MINT
    5: 295,  # CONFIDENTIAL_TRANSFER_ACCOUNT
    6: 1,  # DEFAULT_ACCOUNT_STATE
    7: 0,  # IMMUTABLE_OWNER
    8: 1,  # MEMO_TRANSFER
    9: 0,  # NON_TRANSFERABLE
    10: 52,  # INTEREST_BEARING_CONFIG
    11: 1,  # CPI_GUARD
    12: 32,  # PERMANENT_DELEGATE
    13: 0,  # NON_TRANSFERABLE_ACCOUNT
    14: 64,  # TRANSFER_HOOK
    15: 1,  # TRANSFER_HOOK_ACCOUNT
    16: 65,  # CONFIDENTIAL_TRANSFER_FEE_CONFIG
    17: 64,  # CONFIDENTIAL_TRANSFER_FEE_AMOUNT
    18: 64,  # METADATA_POINTER
    20: 64,  # GROUP_POINTER
    22: 64,  # GROUP_MEMBER_POINTER
    25: 56,  # SCALED_UI_AMOUNT
    26: 33,  # PAUSABLE
    27: 0,  # PAUSABLE_ACCOUNT
    28: 32,  # PERMISSIONED_BURN
}

# Precomputed SPL Token Metadata Interface discriminators
_META_INIT_DISC = spl_discriminator(
    "spl_token_metadata_interface", "initialize_account"
)
_META_UPDATE_FIELD_DISC = spl_discriminator(
    "spl_token_metadata_interface", "updating_field"
)
_META_REMOVE_KEY_DISC = spl_discriminator(
    "spl_token_metadata_interface", "remove_key_ix"
)


class TokenAccountState(IntEnum):
    UNINITIALIZED = 0
    INITIALIZED = 1
    FROZEN = 2


class TokenAccountType(IntEnum):
    UNINITIALIZED = 0
    MINT = 1
    ACCOUNT = 2


class AuthorityType(IntEnum):
    MINT_TOKENS = 0
    FREEZE_ACCOUNT = 1
    ACCOUNT_OWNER = 2
    CLOSE_ACCOUNT = 3
    TRANSFER_FEE_CONFIG = 4
    WITHHELD_WITHDRAW = 5
    CLOSE_MINT = 6
    INTEREST_RATE = 7
    PERMANENT_DELEGATE = 8
    CONFIDENTIAL_TRANSFER_MINT = 9
    TRANSFER_HOOK_PROGRAM_ID = 10
    CONFIDENTIAL_TRANSFER_FEE_CONFIG = 11
    METADATA_POINTER = 12
    GROUP_POINTER = 13
    GROUP_MEMBER_POINTER = 14
    SCALED_UI_AMOUNT = 15
    PAUSE = 16


class TokenExtensionType(IntEnum):
    """Token-2022 extension discriminants as of the current interface."""

    UNINITIALIZED = 0
    TRANSFER_FEE_CONFIG = 1
    TRANSFER_FEE_AMOUNT = 2
    MINT_CLOSE_AUTHORITY = 3
    CONFIDENTIAL_TRANSFER_MINT = 4
    CONFIDENTIAL_TRANSFER_ACCOUNT = 5
    DEFAULT_ACCOUNT_STATE = 6
    IMMUTABLE_OWNER = 7
    MEMO_TRANSFER = 8
    NON_TRANSFERABLE = 9
    INTEREST_BEARING_CONFIG = 10
    CPI_GUARD = 11
    PERMANENT_DELEGATE = 12
    NON_TRANSFERABLE_ACCOUNT = 13
    TRANSFER_HOOK = 14
    TRANSFER_HOOK_ACCOUNT = 15
    CONFIDENTIAL_TRANSFER_FEE_CONFIG = 16
    CONFIDENTIAL_TRANSFER_FEE_AMOUNT = 17
    METADATA_POINTER = 18
    TOKEN_METADATA = 19
    GROUP_POINTER = 20
    TOKEN_GROUP = 21
    GROUP_MEMBER_POINTER = 22
    TOKEN_GROUP_MEMBER = 23
    CONFIDENTIAL_MINT_BURN = 24
    SCALED_UI_AMOUNT = 25
    PAUSABLE = 26
    PAUSABLE_ACCOUNT = 27
    PERMISSIONED_BURN = 28


@dataclass(frozen=True, slots=True)
class TLVExtension:
    """One Token-2022 TLV record."""

    type_id: int
    data: bytes

    @property
    def extension_type(self) -> TokenExtensionType | None:
        try:
            return TokenExtensionType(self.type_id)
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class TransferFee:
    epoch: int
    maximum_fee: int
    transfer_fee_basis_points: int


@dataclass(frozen=True, slots=True)
class TransferFeeConfig:
    transfer_fee_config_authority: PublicKey | None
    withdraw_withheld_authority: PublicKey | None
    withheld_amount: int
    older_transfer_fee: TransferFee
    newer_transfer_fee: TransferFee


@dataclass(frozen=True, slots=True)
class MetadataPointer:
    authority: PublicKey | None
    metadata_address: PublicKey | None


@dataclass(frozen=True, slots=True)
class TokenMetadata:
    update_authority: PublicKey | None
    mint: PublicKey
    name: str
    symbol: str
    uri: str
    additional_metadata: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class TokenMint:
    mint_authority: PublicKey | None
    supply: int
    decimals: int
    is_initialized: bool
    freeze_authority: PublicKey | None
    program_id: PublicKey
    extensions: tuple[TLVExtension, ...] = ()

    def has_extension(self, extension_type: TokenExtensionType | int) -> bool:
        type_id = int(extension_type)
        return any(extension.type_id == type_id for extension in self.extensions)

    def get_extension(
        self, extension_type: TokenExtensionType | int
    ) -> TLVExtension | None:
        type_id = int(extension_type)
        for extension in self.extensions:
            if extension.type_id == type_id:
                return extension
        return None


@dataclass(frozen=True, slots=True)
class TokenAccount:
    mint: PublicKey
    owner: PublicKey
    amount: int
    delegate: PublicKey | None
    state: TokenAccountState
    rent_exempt_reserve: int | None
    delegated_amount: int
    close_authority: PublicKey | None
    program_id: PublicKey
    extensions: tuple[TLVExtension, ...] = ()

    @property
    def is_initialized(self) -> bool:
        return self.state != TokenAccountState.UNINITIALIZED

    @property
    def is_frozen(self) -> bool:
        return self.state == TokenAccountState.FROZEN

    @property
    def is_native(self) -> bool:
        return self.rent_exempt_reserve is not None

    def has_extension(self, extension_type: TokenExtensionType | int) -> bool:
        type_id = int(extension_type)
        return any(extension.type_id == type_id for extension in self.extensions)

    def get_extension(
        self, extension_type: TokenExtensionType | int
    ) -> TLVExtension | None:
        type_id = int(extension_type)
        for extension in self.extensions:
            if extension.type_id == type_id:
                return extension
        return None


class UnsupportedTokenExtensionError(ValueError):
    """Raised when a generic checked transfer cannot safely handle extensions."""


_UNSUPPORTED_TRANSFER_EXTENSIONS = {
    TokenExtensionType.TRANSFER_FEE_CONFIG: (
        "transfer-fee mints require a fee-aware Token-2022 transfer builder"
    ),
    TokenExtensionType.TRANSFER_FEE_AMOUNT: (
        "transfer-fee accounts require a fee-aware Token-2022 transfer builder"
    ),
    TokenExtensionType.TRANSFER_HOOK: (
        "transfer-hook mints require resolving the hook's extra account metas"
    ),
    TokenExtensionType.TRANSFER_HOOK_ACCOUNT: (
        "transfer-hook accounts require resolving the hook's extra account metas"
    ),
    TokenExtensionType.NON_TRANSFERABLE: "non-transferable mints cannot transfer tokens",
    TokenExtensionType.NON_TRANSFERABLE_ACCOUNT: (
        "non-transferable token accounts cannot transfer tokens"
    ),
}


# ============================================================================
# Associated Token Account (ATA) Helpers
# ============================================================================


def get_associated_token_address(
    owner: PublicKeyLike,
    mint: PublicKeyLike,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> PublicKey:
    """Derive an ATA using the selected token program as the middle seed."""
    address, _ = get_associated_token_address_and_bump(owner, mint, token_program_id)
    return address


def get_associated_token_address_and_bump(
    owner: PublicKeyLike,
    mint: PublicKeyLike,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> tuple[PublicKey, int]:
    owner_key = _as_public_key(owner, "owner")
    mint_key = _as_public_key(mint, "mint")
    program_key = _token_program(token_program_id)
    return PublicKey.find_program_address(
        [owner_key._bytes, program_key._bytes, mint_key._bytes],
        ASSOCIATED_TOKEN_PROGRAM_ID,
    )


def create_associated_token_account(
    payer: PublicKeyLike,
    owner: PublicKeyLike,
    mint: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    idempotent: bool = True,
) -> Instruction:
    """Build an Associated Token Account create instruction."""
    payer_key = _as_public_key(payer, "payer")
    owner_key = _as_public_key(owner, "owner")
    mint_key = _as_public_key(mint, "mint")
    program_key = _token_program(token_program_id)
    associated_address = get_associated_token_address(owner_key, mint_key, program_key)
    keys = [
        AccountMeta(payer_key, is_signer=True, is_writable=True),
        AccountMeta(associated_address, is_signer=False, is_writable=True),
        AccountMeta(owner_key, is_signer=False, is_writable=False),
        AccountMeta(mint_key, is_signer=False, is_writable=False),
        AccountMeta(SYSTEM_PROGRAM_ID, is_signer=False, is_writable=False),
        AccountMeta(program_key, is_signer=False, is_writable=False),
    ]
    if not idempotent:
        keys.append(AccountMeta(SYSVAR_RENT_ID, is_signer=False, is_writable=False))
    return Instruction(
        keys=keys,
        program_id=ASSOCIATED_TOKEN_PROGRAM_ID,
        data=b"\x01" if idempotent else b"",
    )


def recover_nested_associated_token_account(
    nested_associated_account: PublicKeyLike,
    nested_token_mint: PublicKeyLike,
    destination_associated_account: PublicKeyLike,
    owner_associated_account: PublicKeyLike,
    owner_token_mint: PublicKeyLike,
    wallet_address: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build an ATA ``RecoverNested`` instruction (discriminant 2)."""
    program_key = _token_program(token_program_id)
    return Instruction(
        keys=[
            AccountMeta(
                _as_public_key(nested_associated_account, "nested_associated_account"),
                False,
                True,
            ),
            AccountMeta(
                _as_public_key(nested_token_mint, "nested_token_mint"), False, False
            ),
            AccountMeta(
                _as_public_key(
                    destination_associated_account, "destination_associated_account"
                ),
                False,
                True,
            ),
            AccountMeta(
                _as_public_key(owner_associated_account, "owner_associated_account"),
                False,
                False,
            ),
            AccountMeta(
                _as_public_key(owner_token_mint, "owner_token_mint"), False, False
            ),
            AccountMeta(_as_public_key(wallet_address, "wallet_address"), True, True),
            AccountMeta(program_key, False, False),
        ],
        program_id=ASSOCIATED_TOKEN_PROGRAM_ID,
        data=b"\x02",
    )


# ============================================================================
# Core SPL Token & Token-2022 Instructions
# ============================================================================


def initialize_mint(
    mint: PublicKeyLike,
    decimals: int,
    mint_authority: PublicKeyLike,
    freeze_authority: PublicKeyLike | None = None,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeMint`` (discriminant 0, requires Rent sysvar)."""
    program_key = _token_program(token_program_id)
    _check_u8(decimals, "decimals")
    data = (
        bytes((0, decimals))
        + _as_public_key(mint_authority, "mint_authority")._bytes
        + _encode_coption_pubkey_ix(freeze_authority, "freeze_authority")
    )
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(mint, "mint"), False, True),
            AccountMeta(SYSVAR_RENT_ID, False, False),
        ],
        program_id=program_key,
        data=data,
    )


def initialize_mint2(
    mint: PublicKeyLike,
    decimals: int,
    mint_authority: PublicKeyLike,
    freeze_authority: PublicKeyLike | None = None,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeMint2`` (discriminant 20, modern rent-sysvar-free variant)."""
    program_key = _token_program(token_program_id)
    _check_u8(decimals, "decimals")
    data = (
        bytes((20, decimals))
        + _as_public_key(mint_authority, "mint_authority")._bytes
        + _encode_coption_pubkey_ix(freeze_authority, "freeze_authority")
    )
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=program_key,
        data=data,
    )


def initialize_account(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeAccount`` (discriminant 1)."""
    program_key = _token_program(token_program_id)
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(account, "account"), False, True),
            AccountMeta(_as_public_key(mint, "mint"), False, False),
            AccountMeta(_as_public_key(owner, "owner"), False, False),
            AccountMeta(SYSVAR_RENT_ID, False, False),
        ],
        program_id=program_key,
        data=b"\x01",
    )


def initialize_account2(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeAccount2`` (discriminant 16)."""
    program_key = _token_program(token_program_id)
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(account, "account"), False, True),
            AccountMeta(_as_public_key(mint, "mint"), False, False),
            AccountMeta(SYSVAR_RENT_ID, False, False),
        ],
        program_id=program_key,
        data=b"\x10" + _as_public_key(owner, "owner")._bytes,
    )


def initialize_account3(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeAccount3`` (discriminant 18, rent-sysvar-free)."""
    program_key = _token_program(token_program_id)
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(account, "account"), False, True),
            AccountMeta(_as_public_key(mint, "mint"), False, False),
        ],
        program_id=program_key,
        data=b"\x12" + _as_public_key(owner, "owner")._bytes,
    )


def initialize_multisig(
    multisig: PublicKeyLike,
    signers: Sequence[PublicKeyLike],
    m: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    rent_sysvar: bool = False,
) -> Instruction:
    """Build ``InitializeMultisig2`` (default) or legacy ``InitializeMultisig``."""
    program_key = _token_program(token_program_id)
    signer_keys = _validate_multisig_signers(signers)
    if not signer_keys:
        raise ValueError("Multisig requires at least 1 signer")
    _check_u8(m, "m")
    if not 1 <= m <= len(signer_keys):
        raise ValueError(f"m ({m}) must be between 1 and {len(signer_keys)}")
    keys = [AccountMeta(_as_public_key(multisig, "multisig"), False, True)]
    if rent_sysvar:
        keys.append(AccountMeta(SYSVAR_RENT_ID, False, False))
    keys.extend(AccountMeta(s, False, False) for s in signer_keys)
    disc = 2 if rent_sysvar else 19
    return Instruction(keys=keys, program_id=program_key, data=bytes((disc, m)))


def transfer(
    source: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``Transfer`` (discriminant 3). Prefer :func:`transfer_checked` for safety."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys, program_id=program_key, data=b"\x03" + _PACK_U64(amount)
    )


def transfer_checked(
    source: PublicKeyLike,
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int,
    decimals: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
    extensions: Iterable[
        TLVExtension | TokenExtensionType | int | TokenMint | TokenAccount
    ] = (),
) -> Instruction:
    """Build the common ``TransferChecked`` instruction (discriminant 12).

    Pass parsed mint/account states or their extensions through ``extensions``
    for a safety check. Extensions that make a generic checked transfer unsafe,
    plus unknown future extensions, are rejected explicitly.
    """
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    _check_u8(decimals, "decimals")
    ensure_transfer_extensions_supported(extensions)

    signer_keys = _validate_multisig_signers(multisig_signers)
    authority_key = _as_public_key(authority, "authority")
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(authority_key, not signer_keys, False),
        *(AccountMeta(signer, True, False) for signer in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=program_key,
        data=b"\x0c" + _PACK_U64(amount) + bytes((decimals,)),
    )


create_transfer_checked_instruction = transfer_checked


def approve(
    source: PublicKeyLike,
    delegate: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``Approve`` (discriminant 4)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(delegate, "delegate"), False, False),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys, program_id=program_key, data=b"\x04" + _PACK_U64(amount)
    )


def approve_checked(
    source: PublicKeyLike,
    mint: PublicKeyLike,
    delegate: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    decimals: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``ApproveChecked`` (discriminant 13)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    _check_u8(decimals, "decimals")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(_as_public_key(delegate, "delegate"), False, False),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=program_key,
        data=b"\x0d" + _PACK_U64(amount) + bytes((decimals,)),
    )


def revoke(
    source: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``Revoke`` (discriminant 5)."""
    program_key = _token_program(token_program_id)
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=program_key, data=b"\x05")


def set_authority(
    account: PublicKeyLike,
    current_authority: PublicKeyLike,
    authority_type: AuthorityType | int,
    new_authority: PublicKeyLike | None = None,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``SetAuthority`` (discriminant 6)."""
    program_key = _token_program(token_program_id)
    auth_type_val = int(authority_type)
    _check_u8(auth_type_val, "authority_type")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(
            _as_public_key(current_authority, "current_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    data = bytes((6, auth_type_val)) + _encode_coption_pubkey_ix(
        new_authority, "new_authority"
    )
    return Instruction(keys=keys, program_id=program_key, data=data)


def mint_to(
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``MintTo`` (discriminant 7)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys, program_id=program_key, data=b"\x07" + _PACK_U64(amount)
    )


def mint_to_checked(
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int,
    decimals: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``MintToChecked`` (discriminant 14)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    _check_u8(decimals, "decimals")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=program_key,
        data=b"\x0e" + _PACK_U64(amount) + bytes((decimals,)),
    )


def burn(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``Burn`` (discriminant 8)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys, program_id=program_key, data=b"\x08" + _PACK_U64(amount)
    )


def burn_checked(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    decimals: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``BurnChecked`` (discriminant 15)."""
    program_key = _token_program(token_program_id)
    amount = _u64(amount, "amount")
    _check_u8(decimals, "decimals")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=program_key,
        data=b"\x0f" + _PACK_U64(amount) + bytes((decimals,)),
    )


def close_account(
    account: PublicKeyLike,
    destination: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``CloseAccount`` (discriminant 9)."""
    program_key = _token_program(token_program_id)
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=program_key, data=b"\x09")


def freeze_account(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    freeze_authority: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``FreezeAccount`` (discriminant 10)."""
    program_key = _token_program(token_program_id)
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(
            _as_public_key(freeze_authority, "freeze_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=program_key, data=b"\x0a")


def thaw_account(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    freeze_authority: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``ThawAccount`` (discriminant 11)."""
    program_key = _token_program(token_program_id)
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(
            _as_public_key(freeze_authority, "freeze_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=program_key, data=b"\x0b")


def sync_native(
    account: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``SyncNative`` (discriminant 17) to sync a wrapped SOL account."""
    program_key = _token_program(token_program_id)
    return Instruction(
        keys=[AccountMeta(_as_public_key(account, "account"), False, True)],
        program_id=program_key,
        data=b"\x11",
    )


# ============================================================================
# Token-2022 Extension Space Calculation & Instructions
# ============================================================================


def get_mint_len(
    extensions: Sequence[TokenExtensionType | int] = (),
    *,
    variable_len_bytes: int = 0,
) -> int:
    """Calculate the exact byte length of a Token-2022 Mint account with extensions.

    ``variable_len_bytes`` covers variable-length TLV extensions (such as
    ``TOKEN_METADATA``) including their 4-byte TLV header when pre-allocating.
    """
    if not extensions and variable_len_bytes == 0:
        return MINT_BASE_SIZE
    size = TOKEN_2022_TLV_OFFSET
    for ext in extensions:
        ext_id = int(ext)
        if ext_id not in _EXTENSION_FIXED_LENGTHS:
            raise ValueError(
                f"Extension {ext_id} is variable-length; pass its size via variable_len_bytes"
            )
        size += 4 + _EXTENSION_FIXED_LENGTHS[ext_id]
    return size + variable_len_bytes


def get_account_len(
    extensions: Sequence[TokenExtensionType | int] = (),
) -> int:
    """Calculate the exact byte length of a Token-2022 Token Account with extensions."""
    if not extensions:
        return TOKEN_ACCOUNT_BASE_SIZE
    size = TOKEN_2022_TLV_OFFSET
    for ext in extensions:
        ext_id = int(ext)
        if ext_id not in _EXTENSION_FIXED_LENGTHS:
            raise ValueError(f"Unknown or variable-length account extension: {ext_id}")
        size += 4 + _EXTENSION_FIXED_LENGTHS[ext_id]
    return size


def calculate_transfer_fee(
    amount: int,
    transfer_fee_basis_points: int,
    maximum_fee: int,
) -> int:
    """Calculate the exact Token-2022 transfer fee (ceiling division, capped at maximum_fee)."""
    amount = _u64(amount, "amount")
    if not 0 <= transfer_fee_basis_points <= MAX_FEE_BASIS_POINTS:
        raise ValueError(
            f"transfer_fee_basis_points must be between 0 and {MAX_FEE_BASIS_POINTS}"
        )
    maximum_fee = _u64(maximum_fee, "maximum_fee")
    if transfer_fee_basis_points == 0 or amount == 0:
        return 0
    if transfer_fee_basis_points == MAX_FEE_BASIS_POINTS:
        return min(amount, maximum_fee)
    numerator = amount * transfer_fee_basis_points
    fee = (numerator + MAX_FEE_BASIS_POINTS - 1) // MAX_FEE_BASIS_POINTS
    return min(fee, maximum_fee)


def initialize_transfer_fee_config(
    mint: PublicKeyLike,
    transfer_fee_config_authority: PublicKeyLike | None,
    withdraw_withheld_authority: PublicKeyLike | None,
    transfer_fee_basis_points: int,
    maximum_fee: int,
) -> Instruction:
    """Build Token-2022 ``InitializeTransferFeeConfig`` (must precede ``InitializeMint``)."""
    if not 0 <= transfer_fee_basis_points <= MAX_FEE_BASIS_POINTS:
        raise ValueError(
            f"transfer_fee_basis_points must be between 0 and {MAX_FEE_BASIS_POINTS}"
        )
    maximum_fee = _u64(maximum_fee, "maximum_fee")
    data = (
        bytes((26, 0))
        + _encode_coption_pubkey_ix(
            transfer_fee_config_authority, "transfer_fee_config_authority"
        )
        + _encode_coption_pubkey_ix(
            withdraw_withheld_authority, "withdraw_withheld_authority"
        )
        + _PACK_U16(transfer_fee_basis_points)
        + _PACK_U64(maximum_fee)
    )
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=data,
    )


def transfer_checked_with_fee(
    source: PublicKeyLike,
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int,
    decimals: int,
    fee: int,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``TransferCheckedWithFee`` (discriminant 26, sub 1)."""
    amount = _u64(amount, "amount")
    _check_u8(decimals, "decimals")
    fee = _u64(fee, "fee")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(source, "source"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    data = bytes((26, 1)) + _PACK_U64(amount) + bytes((decimals,)) + _PACK_U64(fee)
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=data)


def withdraw_withheld_tokens_from_mint(
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    withdraw_withheld_authority: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``WithdrawWithheldTokensFromMint`` (discriminant 26, sub 2)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(
            _as_public_key(withdraw_withheld_authority, "withdraw_withheld_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((26, 2)))


def withdraw_withheld_tokens_from_accounts(
    mint: PublicKeyLike,
    destination: PublicKeyLike,
    withdraw_withheld_authority: PublicKeyLike,
    sources: Sequence[PublicKeyLike],
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``WithdrawWithheldTokensFromAccounts`` (discriminant 26, sub 3)."""
    if not sources or len(sources) > 255:
        raise ValueError("sources must contain between 1 and 255 accounts")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, False),
        AccountMeta(_as_public_key(destination, "destination"), False, True),
        AccountMeta(
            _as_public_key(withdraw_withheld_authority, "withdraw_withheld_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
        *(AccountMeta(_as_public_key(src, "source"), False, True) for src in sources),
    ]
    return Instruction(
        keys=keys,
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((26, 3, len(sources))),
    )


def harvest_withheld_tokens_to_mint(
    mint: PublicKeyLike,
    sources: Sequence[PublicKeyLike],
) -> Instruction:
    """Build Token-2022 ``HarvestWithheldTokensToMint`` (discriminant 26, sub 4)."""
    if not sources:
        raise ValueError("sources cannot be empty")
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        *(AccountMeta(_as_public_key(src, "source"), False, True) for src in sources),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((26, 4)))


def initialize_mint_close_authority(
    mint: PublicKeyLike,
    close_authority: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``InitializeMintCloseAuthority`` (discriminant 25)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((25,))
        + _encode_coption_pubkey_ix(close_authority, "close_authority"),
    )


def initialize_default_account_state(
    mint: PublicKeyLike,
    state: TokenAccountState,
) -> Instruction:
    """Build Token-2022 ``InitializeDefaultAccountState`` (discriminant 28, sub 0)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((28, 0, int(state))),
    )


def update_default_account_state(
    mint: PublicKeyLike,
    freeze_authority: PublicKeyLike,
    state: TokenAccountState,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateDefaultAccountState`` (discriminant 28, sub 1)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(
            _as_public_key(freeze_authority, "freeze_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((28, 1, int(state))),
    )


def initialize_immutable_owner(account: PublicKeyLike) -> Instruction:
    """Build Token-2022 ``InitializeImmutableOwner`` (discriminant 22)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(account, "account"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=b"\x16",
    )


def enable_required_memo_transfers(
    account: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``EnableRequiredMemoTransfers`` (discriminant 30, sub 0)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((30, 0)))


def disable_required_memo_transfers(
    account: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``DisableRequiredMemoTransfers`` (discriminant 30, sub 1)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((30, 1)))


def initialize_non_transferable_mint(mint: PublicKeyLike) -> Instruction:
    """Build Token-2022 ``InitializeNonTransferableMint`` (discriminant 32)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((32,)),
    )


def initialize_permanent_delegate(
    mint: PublicKeyLike,
    delegate: PublicKeyLike,
) -> Instruction:
    """Build Token-2022 ``InitializePermanentDelegate`` (discriminant 35)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((35,)) + _as_public_key(delegate, "delegate")._bytes,
    )


def initialize_interest_bearing_mint(
    mint: PublicKeyLike,
    rate_authority: PublicKeyLike | None,
    rate: int,
) -> Instruction:
    """Build Token-2022 ``InitializeInterestBearingMint`` (discriminant 33, sub 0)."""
    if not -32768 <= rate <= 32767:
        raise ValueError("rate must fit in signed 16-bit integer (basis points)")
    auth_bytes = (
        _as_public_key(rate_authority, "rate_authority")._bytes
        if rate_authority is not None
        else _ZERO_PUBKEY_BYTES
    )
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((33, 0)) + auth_bytes + _PACK_I16(rate),
    )


def update_interest_bearing_mint_rate(
    mint: PublicKeyLike,
    rate_authority: PublicKeyLike,
    rate: int,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateInterestBearingMintRate`` (discriminant 33, sub 1)."""
    if not -32768 <= rate <= 32767:
        raise ValueError("rate must fit in signed 16-bit integer (basis points)")
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(
            _as_public_key(rate_authority, "rate_authority"),
            not signer_keys,
            False,
        ),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(
        keys=keys,
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((33, 1)) + _PACK_I16(rate),
    )


def enable_cpi_guard(
    account: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``EnableCpiGuard`` (discriminant 34, sub 0)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((34, 0)))


def disable_cpi_guard(
    account: PublicKeyLike,
    owner: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``DisableCpiGuard`` (discriminant 34, sub 1)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((34, 1)))


def initialize_transfer_hook(
    mint: PublicKeyLike,
    authority: PublicKeyLike | None,
    transfer_hook_program_id: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``InitializeTransferHook`` (discriminant 36, sub 0)."""
    auth_bytes = (
        _as_public_key(authority, "authority")._bytes
        if authority is not None
        else _ZERO_PUBKEY_BYTES
    )
    hook_bytes = (
        _as_public_key(transfer_hook_program_id, "transfer_hook_program_id")._bytes
        if transfer_hook_program_id is not None
        else _ZERO_PUBKEY_BYTES
    )
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((36, 0)) + auth_bytes + hook_bytes,
    )


def initialize_metadata_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike | None,
    metadata_address: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``InitializeMetadataPointer`` (discriminant 39, sub 0)."""
    auth_bytes = (
        _as_public_key(authority, "authority")._bytes
        if authority is not None
        else _ZERO_PUBKEY_BYTES
    )
    meta_bytes = (
        _as_public_key(metadata_address, "metadata_address")._bytes
        if metadata_address is not None
        else _ZERO_PUBKEY_BYTES
    )
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((39, 0)) + auth_bytes + meta_bytes,
    )


def initialize_token_metadata(
    mint: PublicKeyLike,
    update_authority: PublicKeyLike,
    mint_authority: PublicKeyLike,
    name: str,
    symbol: str,
    uri: str,
    *,
    metadata: PublicKeyLike | None = None,
) -> Instruction:
    """Build Token-2022 ``InitializeTokenMetadata`` (native on-mint metadata)."""
    mint_key = _as_public_key(mint, "mint")
    metadata_key = (
        _as_public_key(metadata, "metadata") if metadata is not None else mint_key
    )
    writer = BorshWriter()
    writer.write_fixed_bytes(_META_INIT_DISC)
    writer.write_string(name)
    writer.write_string(symbol)
    writer.write_string(uri)
    return Instruction(
        keys=[
            AccountMeta(metadata_key, False, True),
            AccountMeta(
                _as_public_key(update_authority, "update_authority"), False, False
            ),
            AccountMeta(mint_key, False, False),
            AccountMeta(_as_public_key(mint_authority, "mint_authority"), True, False),
        ],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=writer.to_bytes(),
    )


def update_token_metadata_field(
    metadata: PublicKeyLike,
    update_authority: PublicKeyLike,
    field: str,
    value: str,
) -> Instruction:
    """Build Token-2022 ``UpdateField`` on a TokenMetadata account.

    Standard fields ``"name"``, ``"symbol"``, and ``"uri"`` encode as their
    enum variants; any other string encodes as a custom ``Field::Key(field)``.
    """
    writer = BorshWriter()
    writer.write_fixed_bytes(_META_UPDATE_FIELD_DISC)
    if field == "name":
        writer.write_u8(0)
    elif field == "symbol":
        writer.write_u8(1)
    elif field == "uri":
        writer.write_u8(2)
    else:
        writer.write_u8(3)
        writer.write_string(field)
    writer.write_string(value)
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(metadata, "metadata"), False, True),
            AccountMeta(
                _as_public_key(update_authority, "update_authority"), True, False
            ),
        ],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=writer.to_bytes(),
    )


def remove_token_metadata_key(
    metadata: PublicKeyLike,
    update_authority: PublicKeyLike,
    key: str,
    *,
    idempotent: bool = True,
) -> Instruction:
    """Build Token-2022 ``RemoveKey`` to delete a custom metadata key."""
    writer = BorshWriter()
    writer.write_fixed_bytes(_META_REMOVE_KEY_DISC)
    writer.write_bool(idempotent)
    writer.write_string(key)
    return Instruction(
        keys=[
            AccountMeta(_as_public_key(metadata, "metadata"), False, True),
            AccountMeta(
                _as_public_key(update_authority, "update_authority"), True, False
            ),
        ],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=writer.to_bytes(),
    )


def initialize_pausable_config(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
) -> Instruction:
    """Build Token-2022 ``InitializePausableConfig`` (discriminant 44, sub 0)."""
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((44, 0)) + _as_public_key(authority, "authority")._bytes,
    )


def pause_mint(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``Pause`` (discriminant 44, sub 1)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((44, 1)))


def resume_mint(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``Resume`` (discriminant 44, sub 2)."""
    signer_keys = _validate_multisig_signers(multisig_signers)
    keys = [
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=bytes((44, 2)))


# ============================================================================
# Safety Checks & Exact Amount Conversion
# ============================================================================


def ensure_transfer_extensions_supported(
    extensions: Iterable[
        TLVExtension | TokenExtensionType | int | TokenMint | TokenAccount
    ],
) -> None:
    """Reject extensions requiring logic absent from a basic checked transfer."""
    for value in extensions:
        nested: Iterable[TLVExtension | TokenExtensionType | int]
        if isinstance(value, (TokenMint, TokenAccount)):
            nested = value.extensions
        else:
            nested = (value,)
        for extension in nested:
            type_id = (
                extension.type_id
                if isinstance(extension, TLVExtension)
                else int(extension)
            )
            try:
                extension_type = TokenExtensionType(type_id)
            except ValueError as error:
                raise UnsupportedTokenExtensionError(
                    f"unknown Token-2022 extension {type_id} may require "
                    "specialized transfer handling"
                ) from error
            reason = _UNSUPPORTED_TRANSFER_EXTENSIONS.get(extension_type)
            if reason is not None:
                raise UnsupportedTokenExtensionError(reason)


def token_amount_to_base_units(
    amount: Decimal | int | float | str,
    decimals: int,
) -> int:
    """Convert a UI token amount to its exact unsigned 64-bit base units."""
    _check_u8(decimals, "decimals")
    if isinstance(amount, bool):
        raise TypeError("amount must be numeric")
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError) as error:
        raise TypeError("amount must be numeric") from error
    if not value.is_finite() or value < 0:
        raise ValueError("amount must be a non-negative finite number")
    with localcontext() as context:
        context.prec = max(28, len(value.as_tuple().digits) + decimals + 1)
        base_units = value * (10**decimals)
    if base_units != base_units.to_integral_value():
        raise ValueError(f"amount cannot contain more than {decimals} decimal places")
    return _u64(int(base_units), "amount in base units")


# ============================================================================
# State & TLV Extension Decoders
# ============================================================================


def parse_mint(
    data: bytes | bytearray | memoryview,
    program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> TokenMint:
    """Parse the 82-byte mint base and any Token-2022 TLV extensions."""
    raw = bytes(data) if type(data) is not bytes else data
    program_key = _token_program(program_id)
    extensions = _state_extensions(
        raw,
        base_size=MINT_BASE_SIZE,
        account_type=TokenAccountType.MINT,
        program_id=program_key,
    )
    if len(raw) < MINT_BASE_SIZE:
        raise ValueError(f"Mint data must contain at least {MINT_BASE_SIZE} bytes")
    initialized = raw[45]
    if initialized not in (0, 1):
        raise ValueError("Mint initialization flag is invalid")
    return TokenMint(
        mint_authority=_coption_public_key(raw[0:36], "mint authority"),
        supply=int.from_bytes(raw[36:44], "little"),
        decimals=raw[44],
        is_initialized=bool(initialized),
        freeze_authority=_coption_public_key(raw[46:82], "freeze authority"),
        program_id=program_key,
        extensions=extensions,
    )


def parse_token_account(
    data: bytes | bytearray | memoryview,
    program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> TokenAccount:
    """Parse the 165-byte token-account base and Token-2022 TLV extensions."""
    raw = bytes(data) if type(data) is not bytes else data
    program_key = _token_program(program_id)
    extensions = _state_extensions(
        raw,
        base_size=TOKEN_ACCOUNT_BASE_SIZE,
        account_type=TokenAccountType.ACCOUNT,
        program_id=program_key,
    )
    if len(raw) < TOKEN_ACCOUNT_BASE_SIZE:
        raise ValueError(
            f"Token account data must contain at least {TOKEN_ACCOUNT_BASE_SIZE} bytes"
        )
    try:
        state = TokenAccountState(raw[108])
    except ValueError as error:
        raise ValueError("Token account state is invalid") from error
    return TokenAccount(
        mint=PublicKey._from_trusted_bytes(raw[0:32]),
        owner=PublicKey._from_trusted_bytes(raw[32:64]),
        amount=int.from_bytes(raw[64:72], "little"),
        delegate=_coption_public_key(raw[72:108], "delegate"),
        state=state,
        rent_exempt_reserve=_coption_u64(raw[109:121], "native reserve"),
        delegated_amount=int.from_bytes(raw[121:129], "little"),
        close_authority=_coption_public_key(raw[129:165], "close authority"),
        program_id=program_key,
        extensions=extensions,
    )


def parse_tlv_extensions(
    data: bytes | bytearray | memoryview,
) -> tuple[TLVExtension, ...]:
    """Parse Token-2022 TLV records, retaining records with unknown type IDs."""
    raw = bytes(data) if type(data) is not bytes else data
    extensions: list[TLVExtension] = []
    offset = 0
    total_len = len(raw)
    while offset < total_len:
        rem = total_len - offset
        if rem < 2:
            if any(raw[offset:]):
                raise ValueError("Token-2022 TLV data ends inside an extension type")
            break
        type_id = int.from_bytes(raw[offset : offset + 2], "little")
        if type_id == TokenExtensionType.UNINITIALIZED:
            if any(raw[offset:]):
                raise ValueError("Non-zero data follows the Token-2022 TLV terminator")
            break
        if rem < 4:
            raise ValueError("Token-2022 TLV data ends inside an extension header")
        length = int.from_bytes(raw[offset + 2 : offset + 4], "little")
        value_end = offset + 4 + length
        if value_end > total_len:
            raise ValueError("Token-2022 TLV extension exceeds the account data")
        extensions.append(TLVExtension(type_id, raw[offset + 4 : value_end]))
        offset = value_end
    return tuple(extensions)


def parse_transfer_fee_config(data: bytes | TLVExtension) -> TransferFeeConfig:
    """Decode a Token-2022 ``TransferFeeConfig`` TLV payload (108 bytes)."""
    raw = data.data if isinstance(data, TLVExtension) else bytes(data)
    if len(raw) < 108:
        raise ValueError("TransferFeeConfig data must contain 108 bytes")
    older_epoch, older_max, older_bps = struct.unpack_from("<QQH", raw, 72)
    newer_epoch, newer_max, newer_bps = struct.unpack_from("<QQH", raw, 90)
    return TransferFeeConfig(
        transfer_fee_config_authority=_optional_nonzero_pubkey(raw[0:32]),
        withdraw_withheld_authority=_optional_nonzero_pubkey(raw[32:64]),
        withheld_amount=int.from_bytes(raw[64:72], "little"),
        older_transfer_fee=TransferFee(older_epoch, older_max, older_bps),
        newer_transfer_fee=TransferFee(newer_epoch, newer_max, newer_bps),
    )


def parse_metadata_pointer(data: bytes | TLVExtension) -> MetadataPointer:
    """Decode a Token-2022 ``MetadataPointer`` TLV payload (64 bytes)."""
    raw = data.data if isinstance(data, TLVExtension) else bytes(data)
    if len(raw) < 64:
        raise ValueError("MetadataPointer data must contain 64 bytes")
    return MetadataPointer(
        authority=_optional_nonzero_pubkey(raw[0:32]),
        metadata_address=_optional_nonzero_pubkey(raw[32:64]),
    )


def parse_token_metadata(data: bytes | TLVExtension) -> TokenMetadata:
    """Decode a Token-2022 ``TokenMetadata`` TLV payload."""
    raw = data.data if isinstance(data, TLVExtension) else bytes(data)
    reader = BorshReader(raw)
    update_auth = _optional_nonzero_pubkey(reader.read_fixed_bytes(32))
    mint = reader.read_pubkey()
    name = reader.read_string()
    symbol = reader.read_string()
    uri = reader.read_string()
    extra_count = reader.read_u32()
    extra = tuple(
        (reader.read_string(), reader.read_string()) for _ in range(extra_count)
    )
    return TokenMetadata(
        update_authority=update_auth,
        mint=mint,
        name=name,
        symbol=symbol,
        uri=uri,
        additional_metadata=extra,
    )


# ============================================================================
# Internal Helpers
# ============================================================================


def _state_extensions(
    raw: bytes,
    *,
    base_size: int,
    account_type: TokenAccountType,
    program_id: PublicKey,
) -> tuple[TLVExtension, ...]:
    if len(raw) < base_size:
        return ()
    if program_id == TOKEN_PROGRAM_ID:
        if len(raw) != base_size:
            raise ValueError(
                "Legacy SPL Token state cannot contain Token-2022 extensions"
            )
        return ()
    if len(raw) == base_size:
        return ()
    if len(raw) < TOKEN_2022_TLV_OFFSET:
        raise ValueError("Extended Token-2022 state is missing its account type")

    padding = raw[base_size:TOKEN_2022_ACCOUNT_TYPE_OFFSET]
    if any(padding):
        raise ValueError("Token-2022 base-state padding must be zero")
    actual_type = raw[TOKEN_2022_ACCOUNT_TYPE_OFFSET]
    if actual_type != account_type:
        raise ValueError(
            f"Token-2022 account type {actual_type} does not match {account_type.name.lower()}"
        )
    return parse_tlv_extensions(raw[TOKEN_2022_TLV_OFFSET:])


def _optional_nonzero_pubkey(raw: bytes) -> PublicKey | None:
    if raw == _ZERO_PUBKEY_BYTES:
        return None
    return PublicKey._from_trusted_bytes(raw)


def _coption_public_key(data: bytes, field: str) -> PublicKey | None:
    if len(data) != 36:
        raise ValueError(f"{field} option must contain 36 bytes")
    tag = int.from_bytes(data[:4], "little")
    if tag == 0:
        return None
    if tag == 1:
        return PublicKey._from_trusted_bytes(data[4:])
    raise ValueError(f"{field} option tag is invalid")


def _coption_u64(data: bytes, field: str) -> int | None:
    if len(data) != 12:
        raise ValueError(f"{field} option must contain 12 bytes")
    tag = int.from_bytes(data[:4], "little")
    if tag == 0:
        return None
    if tag == 1:
        return int.from_bytes(data[4:], "little")
    raise ValueError(f"{field} option tag is invalid")


def _encode_coption_pubkey_ix(value: PublicKeyLike | None, field: str) -> bytes:
    if value is None:
        return b"\x00"
    return b"\x01" + _as_public_key(value, field)._bytes


def _as_public_key(value: PublicKeyLike, field: str) -> PublicKey:
    if isinstance(value, PublicKey):
        return value
    try:
        return PublicKey(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Invalid {field} public key") from error


def _token_program(value: PublicKeyLike) -> PublicKey:
    program_id = _as_public_key(value, "token program")
    if program_id not in TOKEN_PROGRAM_IDS:
        raise ValueError("token_program_id must be SPL Token or Token-2022")
    return program_id


def _validate_multisig_signers(
    multisig_signers: Sequence[PublicKeyLike],
) -> list[PublicKey]:
    signer_keys = [
        _as_public_key(signer, "multisig signer") for signer in multisig_signers
    ]
    if len(signer_keys) > MAX_SIGNERS:
        raise ValueError(f"A token multisig may contain at most {MAX_SIGNERS} signers")
    if len(set(signer_keys)) != len(signer_keys):
        raise ValueError("multisig_signers cannot contain duplicates")
    return signer_keys


def _check_u8(value: int, field: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{field} must be an integer")
    if not 0 <= value <= 255:
        raise ValueError(f"{field} must fit in an unsigned byte")


def _u64(value: int, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{field} must be an integer")
    if not 0 <= value <= U64_MAX:
        raise ValueError(f"{field} must fit in an unsigned 64-bit integer")
    return value


__all__ = [
    "ASSOCIATED_TOKEN_PROGRAM_ID",
    "MINT_BASE_SIZE",
    "MULTISIG_SIZE",
    "NATIVE_MINT",
    "NATIVE_MINT_2022",
    "TOKEN_2022_PROGRAM_ID",
    "TOKEN_ACCOUNT_BASE_SIZE",
    "TOKEN_PROGRAM_ID",
    "TOKEN_PROGRAM_IDS",
    "AuthorityType",
    "MetadataPointer",
    "TLVExtension",
    "TokenAccount",
    "TokenAccountState",
    "TokenAccountType",
    "TokenExtensionType",
    "TokenMetadata",
    "TokenMint",
    "TransferFee",
    "TransferFeeConfig",
    "UnsupportedTokenExtensionError",
    "approve",
    "approve_checked",
    "burn",
    "burn_checked",
    "calculate_transfer_fee",
    "close_account",
    "create_associated_token_account",
    "create_transfer_checked_instruction",
    "disable_cpi_guard",
    "disable_required_memo_transfers",
    "enable_cpi_guard",
    "enable_required_memo_transfers",
    "ensure_transfer_extensions_supported",
    "freeze_account",
    "get_account_len",
    "get_associated_token_address",
    "get_associated_token_address_and_bump",
    "get_mint_len",
    "harvest_withheld_tokens_to_mint",
    "initialize_account",
    "initialize_account2",
    "initialize_account3",
    "initialize_default_account_state",
    "initialize_immutable_owner",
    "initialize_interest_bearing_mint",
    "initialize_metadata_pointer",
    "initialize_mint",
    "initialize_mint2",
    "initialize_mint_close_authority",
    "initialize_multisig",
    "initialize_non_transferable_mint",
    "initialize_pausable_config",
    "initialize_permanent_delegate",
    "initialize_token_metadata",
    "initialize_transfer_fee_config",
    "initialize_transfer_hook",
    "mint_to",
    "mint_to_checked",
    "parse_metadata_pointer",
    "parse_mint",
    "parse_tlv_extensions",
    "parse_token_account",
    "parse_token_metadata",
    "parse_transfer_fee_config",
    "pause_mint",
    "recover_nested_associated_token_account",
    "remove_token_metadata_key",
    "resume_mint",
    "revoke",
    "set_authority",
    "sync_native",
    "thaw_account",
    "token_amount_to_base_units",
    "transfer",
    "transfer_checked",
    "transfer_checked_with_fee",
    "update_default_account_state",
    "update_interest_bearing_mint_rate",
    "update_token_metadata_field",
    "withdraw_withheld_tokens_from_accounts",
    "withdraw_withheld_tokens_from_mint",
]
