"""Complete pure-Python SPL Token and Token-2022 (Token Extensions) SDK.

Supports both the classic SPL Token program and Token-2022, including:
- Program-aware Associated Token Account (ATA) derivation, creation, and nested recovery
- All core SPL Token / Token-2022 instructions (mint, account, multisig, transfer, approve,
  revoke, set_authority, mint_to, burn, close, freeze, thaw, sync_native)
- Token-2022 extension space calculation (``get_mint_len`` / ``get_account_len``)
- Token-2022 extension instructions (TransferFee, MintCloseAuthority, DefaultAccountState,
  ImmutableOwner, MemoTransfer, NonTransferable, PermanentDelegate, InterestBearing,
  CpiGuard, TransferHook, MetadataPointer, TokenMetadata, Pausable, GroupPointer,
  GroupMemberPointer, TokenGroup, ScaledUiAmount, PermissionedBurn)
- Mint/Account state parsers plus structured & opaque TLV extension decoding
- Fail-closed safety checks on generic ``transfer_checked`` for fee/hook/non-transferable mints
"""

from __future__ import annotations

import math
import re
import struct
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from enum import IntEnum
from typing import Any, TypeVar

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
T = TypeVar("T")
_SECONDS_PER_YEAR = 60.0 * 60.0 * 24.0 * 365.24
_UI_AMOUNT_PATTERN = re.compile(
    r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)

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
    16: 129,  # CONFIDENTIAL_TRANSFER_FEE_CONFIG
    17: 64,  # CONFIDENTIAL_TRANSFER_FEE_AMOUNT
    18: 64,  # METADATA_POINTER
    20: 64,  # GROUP_POINTER
    21: 80,  # TOKEN_GROUP
    22: 64,  # GROUP_MEMBER_POINTER
    23: 72,  # TOKEN_GROUP_MEMBER
    24: 196,  # CONFIDENTIAL_MINT_BURN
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
_META_AUTHORITY_DISC = spl_discriminator(
    "spl_token_metadata_interface", "update_the_authority"
)
_META_EMIT_DISC = spl_discriminator("spl_token_metadata_interface", "emitter")

# Precomputed SPL Token Group Interface discriminators
_GROUP_INIT_DISC = spl_discriminator(
    "spl_token_group_interface", "initialize_token_group"
)
_GROUP_MAX_SIZE_DISC = spl_discriminator(
    "spl_token_group_interface", "update_group_max_size"
)
_GROUP_AUTHORITY_DISC = spl_discriminator(
    "spl_token_group_interface", "update_authority"
)
_MEMBER_INIT_DISC = spl_discriminator("spl_token_group_interface", "initialize_member")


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
    PERMISSIONED_BURN = 17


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
    """A Token-2022 fee schedule and the epoch from which it applies."""

    epoch: int
    maximum_fee: int
    transfer_fee_basis_points: int

    def calculate_fee(self, pre_fee_amount: int) -> int:
        """Return the fee withheld from a transfer of ``pre_fee_amount``.

        Args:
            pre_fee_amount: Base units sent.

        Example:
            fee = TransferFee(0, 5_000, 100).calculate_fee(10_000)  # 100
        """
        return calculate_transfer_fee(
            pre_fee_amount, self.transfer_fee_basis_points, self.maximum_fee
        )

    def calculate_post_fee_amount(self, pre_fee_amount: int) -> int:
        """Return what the recipient nets from a transfer of ``pre_fee_amount``.

        Args:
            pre_fee_amount: Base units sent.

        Example:
            net = TransferFee(0, 5_000, 100).calculate_post_fee_amount(10_000)  # 9_900
        """
        return pre_fee_amount - self.calculate_fee(pre_fee_amount)

    def calculate_pre_fee_amount(self, post_fee_amount: int) -> int:
        """Return the smallest amount to send so the recipient nets the target.

        Args:
            post_fee_amount: Base units the recipient should receive.

        Example:
            gross = TransferFee(0, 5_000, 100).calculate_pre_fee_amount(9_900)  # 10_000
        """
        return calculate_pre_fee_amount(
            post_fee_amount, self.transfer_fee_basis_points, self.maximum_fee
        )

    def calculate_inverse_fee(self, post_fee_amount: int) -> int:
        """Return the fee withheld when the recipient nets ``post_fee_amount``.

        Args:
            post_fee_amount: Base units the recipient should receive.

        Example:
            fee = TransferFee(0, 5_000, 100).calculate_inverse_fee(9_900)  # 100
        """
        return calculate_inverse_fee(
            post_fee_amount, self.transfer_fee_basis_points, self.maximum_fee
        )


@dataclass(frozen=True, slots=True)
class TransferFeeConfig:
    """Decoded ``TRANSFER_FEE_CONFIG`` mint extension."""

    transfer_fee_config_authority: PublicKey | None
    withdraw_withheld_authority: PublicKey | None
    withheld_amount: int
    older_transfer_fee: TransferFee
    newer_transfer_fee: TransferFee

    def get_epoch_fee(self, epoch: int) -> TransferFee:
        """Return the fee schedule in force during ``epoch``.

        Args:
            epoch: Cluster epoch, for example ``client.get_epoch_info().epoch``.

        Example:
            fee = fee_config.get_epoch_fee(700)
        """
        if epoch >= self.newer_transfer_fee.epoch:
            return self.newer_transfer_fee
        return self.older_transfer_fee

    def calculate_epoch_fee(self, epoch: int, pre_fee_amount: int) -> int:
        """Return the fee withheld from a transfer sent during ``epoch``.

        Args:
            epoch: Cluster epoch of the transfer.
            pre_fee_amount: Base units sent.

        Example:
            fee = fee_config.calculate_epoch_fee(700, 1_000_000)
        """
        return self.get_epoch_fee(epoch).calculate_fee(pre_fee_amount)

    def calculate_inverse_epoch_fee(self, epoch: int, post_fee_amount: int) -> int:
        """Return the fee withheld when the recipient nets ``post_fee_amount``.

        Args:
            epoch: Cluster epoch of the transfer.
            post_fee_amount: Base units the recipient should receive.

        Example:
            fee = fee_config.calculate_inverse_epoch_fee(700, 990_000)
        """
        return self.get_epoch_fee(epoch).calculate_inverse_fee(post_fee_amount)


@dataclass(frozen=True, slots=True)
class InterestBearingConfig:
    """Decoded ``INTEREST_BEARING_CONFIG`` mint extension (rates in basis points)."""

    rate_authority: PublicKey | None
    initialization_timestamp: int
    pre_update_average_rate: int
    last_update_timestamp: int
    current_rate: int

    def _total_scale(self, decimals: int, unix_timestamp: int) -> float:
        _check_u8(decimals, "decimals")
        before = _i64(
            self.last_update_timestamp - self.initialization_timestamp, "timespan"
        )
        after = _i64(
            _i64(unix_timestamp, "unix_timestamp") - self.last_update_timestamp,
            "timespan",
        )
        return (
            _interest_growth(self.pre_update_average_rate, before)
            * _interest_growth(self.current_rate, after)
            / _float_power_of_ten(decimals)
        )

    def amount_to_ui_amount(
        self, amount: int, decimals: int, unix_timestamp: int
    ) -> str:
        """Return the interest-adjusted UI amount as the program displays it.

        Uses 64-bit floats like the program, so it is for display only.

        Args:
            amount: Base units.
            decimals: Decimals of the mint.
            unix_timestamp: Time to accrue interest up to.

        Example:
            text = interest_config.amount_to_ui_amount(1_000_000, 6, 1_760_000_000)
        """
        value = float(_u64(amount, "amount")) * self._total_scale(
            decimals, unix_timestamp
        )
        return _format_ui_amount(value, decimals)

    def ui_amount_to_amount(
        self, ui_amount: str, decimals: int, unix_timestamp: int
    ) -> int:
        """Convert an interest-adjusted UI amount back to base units, rounding.

        Args:
            ui_amount: Decimal text such as ``"1.5"``.
            decimals: Decimals of the mint.
            unix_timestamp: Time interest is accrued up to.

        Example:
            units = interest_config.ui_amount_to_amount("1.5", 6, 1_760_000_000)
        """
        value = _divide_ui_amount(
            ui_amount, self._total_scale(decimals, unix_timestamp)
        )
        whole = int(value)
        return min(whole + (value - whole >= 0.5), U64_MAX)


@dataclass(frozen=True, slots=True)
class ScaledUiAmountConfig:
    """Decoded ``SCALED_UI_AMOUNT`` mint extension."""

    authority: PublicKey | None
    multiplier: float
    new_multiplier_effective_timestamp: int
    new_multiplier: float

    def current_multiplier(self, unix_timestamp: int) -> float:
        """Return the multiplier in force at ``unix_timestamp``.

        Args:
            unix_timestamp: Time to evaluate.

        Example:
            factor = scaled_config.current_multiplier(1_760_000_000)
        """
        if unix_timestamp >= self.new_multiplier_effective_timestamp:
            return self.new_multiplier
        return self.multiplier

    def amount_to_ui_amount(
        self, amount: int, decimals: int, unix_timestamp: int
    ) -> str:
        """Return the scaled UI amount as the program displays it.

        The scaled base units are truncated before applying decimals. Uses
        64-bit floats like the program, so it is for display only.

        Args:
            amount: Base units.
            decimals: Decimals of the mint.
            unix_timestamp: Time used to select the multiplier.

        Example:
            text = scaled_config.amount_to_ui_amount(1_000_000, 6, 1_760_000_000)
        """
        _check_u8(decimals, "decimals")
        scaled = float(_u64(amount, "amount")) * self.current_multiplier(unix_timestamp)
        if math.isfinite(scaled):
            scaled = float(math.trunc(scaled))
        return _format_ui_amount(scaled / _float_power_of_ten(decimals), decimals)

    def ui_amount_to_amount(
        self, ui_amount: str, decimals: int, unix_timestamp: int
    ) -> int:
        """Convert a scaled UI amount back to base units, truncating.

        Args:
            ui_amount: Decimal text such as ``"1.5"``.
            decimals: Decimals of the mint.
            unix_timestamp: Time used to select the multiplier.

        Example:
            units = scaled_config.ui_amount_to_amount("1.5", 6, 1_760_000_000)
        """
        _check_u8(decimals, "decimals")
        scale = self.current_multiplier(unix_timestamp) / _float_power_of_ten(decimals)
        return min(int(_divide_ui_amount(ui_amount, scale)), U64_MAX)


@dataclass(frozen=True, slots=True)
class MintCloseAuthority:
    """Decoded ``MINT_CLOSE_AUTHORITY`` mint extension."""

    close_authority: PublicKey | None


@dataclass(frozen=True, slots=True)
class PermanentDelegate:
    """Decoded ``PERMANENT_DELEGATE`` mint extension."""

    delegate: PublicKey | None


@dataclass(frozen=True, slots=True)
class DefaultAccountState:
    """Decoded ``DEFAULT_ACCOUNT_STATE`` mint extension."""

    state: TokenAccountState


@dataclass(frozen=True, slots=True)
class TransferHook:
    """Decoded ``TRANSFER_HOOK`` mint extension."""

    authority: PublicKey | None
    program_id: PublicKey | None


@dataclass(frozen=True, slots=True)
class TransferHookAccount:
    """Decoded ``TRANSFER_HOOK_ACCOUNT`` account extension."""

    transferring: bool


@dataclass(frozen=True, slots=True)
class PausableConfig:
    """Decoded ``PAUSABLE`` mint extension."""

    authority: PublicKey | None
    paused: bool


@dataclass(frozen=True, slots=True)
class GroupPointer:
    """Decoded ``GROUP_POINTER`` mint extension."""

    authority: PublicKey | None
    group_address: PublicKey | None


@dataclass(frozen=True, slots=True)
class GroupMemberPointer:
    """Decoded ``GROUP_MEMBER_POINTER`` mint extension."""

    authority: PublicKey | None
    member_address: PublicKey | None


@dataclass(frozen=True, slots=True)
class TokenGroup:
    """Decoded ``TOKEN_GROUP`` mint extension."""

    update_authority: PublicKey | None
    mint: PublicKey
    size: int
    max_size: int


@dataclass(frozen=True, slots=True)
class TokenGroupMember:
    """Decoded ``TOKEN_GROUP_MEMBER`` mint extension."""

    mint: PublicKey
    group: PublicKey
    member_number: int


@dataclass(frozen=True, slots=True)
class PermissionedBurnConfig:
    """Decoded ``PERMISSIONED_BURN`` mint extension."""

    authority: PublicKey | None


@dataclass(frozen=True, slots=True)
class TransferFeeAmount:
    """Decoded ``TRANSFER_FEE_AMOUNT`` account extension."""

    withheld_amount: int


@dataclass(frozen=True, slots=True)
class CpiGuard:
    """Decoded ``CPI_GUARD`` account extension."""

    lock_cpi: bool


@dataclass(frozen=True, slots=True)
class MemoTransfer:
    """Decoded ``MEMO_TRANSFER`` account extension."""

    require_incoming_transfer_memos: bool


@dataclass(frozen=True, slots=True)
class ExtensionMarker:
    """A Token-2022 extension that carries no data, such as ``IMMUTABLE_OWNER``."""

    extension_type: TokenExtensionType


@dataclass(frozen=True, slots=True)
class ConfidentialTransferMint:
    """Decoded ``CONFIDENTIAL_TRANSFER_MINT`` config (keys only, no proofs)."""

    authority: PublicKey | None
    auto_approve_new_accounts: bool
    auditor_elgamal_pubkey: bytes | None


@dataclass(frozen=True, slots=True)
class ConfidentialTransferFeeConfig:
    """Decoded ``CONFIDENTIAL_TRANSFER_FEE_CONFIG`` (the amount stays encrypted)."""

    authority: PublicKey | None
    withdraw_withheld_authority_elgamal_pubkey: bytes
    harvest_to_mint_enabled: bool
    withheld_amount: bytes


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
    """Decoded mint, returned by :func:`parse_mint`.

    Each supported extension has a typed property that is None when the mint
    lacks it. Reading a malformed extension raises ``ValueError``.

    Example:
        mint_state = parse_mint(account_data, TOKEN_2022_PROGRAM_ID)
        if mint_state.transfer_fee_config:
            fee = mint_state.transfer_fee_config.calculate_epoch_fee(epoch, amount)
    """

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
        """Return the raw, undecoded TLV entry for an extension, or None if absent.

        Use a typed property such as ``transfer_fee_config`` for decoded values, or
        :func:`parse_extension` on the returned entry.

        Args:
            extension_type: Extension to look up.

        Example:
            entry = mint_state.get_extension(TokenExtensionType.TRANSFER_FEE_CONFIG)
        """
        type_id = int(extension_type)
        for extension in self.extensions:
            if extension.type_id == type_id:
                return extension
        return None

    @property
    def transfer_fee_config(self) -> TransferFeeConfig | None:
        """Decoded ``TRANSFER_FEE_CONFIG`` extension, or None when absent."""
        return _decode_extension(
            self, parse_transfer_fee_config, TokenExtensionType.TRANSFER_FEE_CONFIG
        )

    @property
    def mint_close_authority(self) -> MintCloseAuthority | None:
        """Decoded ``MINT_CLOSE_AUTHORITY`` extension, or None when absent."""
        return _decode_extension(
            self, parse_mint_close_authority, TokenExtensionType.MINT_CLOSE_AUTHORITY
        )

    @property
    def permanent_delegate(self) -> PermanentDelegate | None:
        """Decoded ``PERMANENT_DELEGATE`` extension, or None when absent."""
        return _decode_extension(
            self, parse_permanent_delegate, TokenExtensionType.PERMANENT_DELEGATE
        )

    @property
    def default_account_state(self) -> DefaultAccountState | None:
        """Decoded ``DEFAULT_ACCOUNT_STATE`` extension, or None when absent."""
        return _decode_extension(
            self, parse_default_account_state, TokenExtensionType.DEFAULT_ACCOUNT_STATE
        )

    @property
    def interest_bearing_config(self) -> InterestBearingConfig | None:
        """Decoded ``INTEREST_BEARING_CONFIG`` extension, or None when absent."""
        return _decode_extension(
            self,
            parse_interest_bearing_config,
            TokenExtensionType.INTEREST_BEARING_CONFIG,
        )

    @property
    def scaled_ui_amount_config(self) -> ScaledUiAmountConfig | None:
        """Decoded ``SCALED_UI_AMOUNT`` extension, or None when absent."""
        return _decode_extension(
            self, parse_scaled_ui_amount_config, TokenExtensionType.SCALED_UI_AMOUNT
        )

    @property
    def transfer_hook(self) -> TransferHook | None:
        """Decoded ``TRANSFER_HOOK`` extension, or None when absent."""
        return _decode_extension(
            self, parse_transfer_hook, TokenExtensionType.TRANSFER_HOOK
        )

    @property
    def pausable_config(self) -> PausableConfig | None:
        """Decoded ``PAUSABLE`` extension, or None when absent."""
        return _decode_extension(
            self, parse_pausable_config, TokenExtensionType.PAUSABLE
        )

    @property
    def permissioned_burn_config(self) -> PermissionedBurnConfig | None:
        """Decoded ``PERMISSIONED_BURN`` extension, or None when absent."""
        return _decode_extension(
            self, parse_permissioned_burn_config, TokenExtensionType.PERMISSIONED_BURN
        )

    @property
    def metadata_pointer(self) -> MetadataPointer | None:
        """Decoded ``METADATA_POINTER`` extension, or None when absent."""
        return _decode_extension(
            self, parse_metadata_pointer, TokenExtensionType.METADATA_POINTER
        )

    @property
    def token_metadata(self) -> TokenMetadata | None:
        """Decoded ``TOKEN_METADATA`` extension, or None when absent."""
        return _decode_extension(
            self, parse_token_metadata, TokenExtensionType.TOKEN_METADATA
        )

    @property
    def group_pointer(self) -> GroupPointer | None:
        """Decoded ``GROUP_POINTER`` extension, or None when absent."""
        return _decode_extension(
            self, parse_group_pointer, TokenExtensionType.GROUP_POINTER
        )

    @property
    def token_group(self) -> TokenGroup | None:
        """Decoded ``TOKEN_GROUP`` extension, or None when absent."""
        return _decode_extension(
            self, parse_token_group, TokenExtensionType.TOKEN_GROUP
        )

    @property
    def group_member_pointer(self) -> GroupMemberPointer | None:
        """Decoded ``GROUP_MEMBER_POINTER`` extension, or None when absent."""
        return _decode_extension(
            self, parse_group_member_pointer, TokenExtensionType.GROUP_MEMBER_POINTER
        )

    @property
    def token_group_member(self) -> TokenGroupMember | None:
        """Decoded ``TOKEN_GROUP_MEMBER`` extension, or None when absent."""
        return _decode_extension(
            self, parse_token_group_member, TokenExtensionType.TOKEN_GROUP_MEMBER
        )

    @property
    def confidential_transfer_mint(self) -> ConfidentialTransferMint | None:
        """Decoded ``CONFIDENTIAL_TRANSFER_MINT`` extension, or None when absent."""
        return _decode_extension(
            self,
            parse_confidential_transfer_mint,
            TokenExtensionType.CONFIDENTIAL_TRANSFER_MINT,
        )

    @property
    def confidential_transfer_fee_config(self) -> ConfidentialTransferFeeConfig | None:
        """Decoded ``CONFIDENTIAL_TRANSFER_FEE_CONFIG`` extension, or None when absent."""
        return _decode_extension(
            self,
            parse_confidential_transfer_fee_config,
            TokenExtensionType.CONFIDENTIAL_TRANSFER_FEE_CONFIG,
        )


@dataclass(frozen=True, slots=True)
class TokenAccount:
    """Decoded token account, returned by :func:`parse_token_account`.

    Each supported extension has a typed property that is None when the account
    lacks it. Reading a malformed extension raises ``ValueError``.
    """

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
        """Return the raw, undecoded TLV entry for an extension, or None if absent.

        Use a typed property such as ``transfer_fee_amount`` for decoded values, or
        :func:`parse_extension` on the returned entry.

        Args:
            extension_type: Extension to look up.

        Example:
            entry = account_state.get_extension(TokenExtensionType.TRANSFER_FEE_AMOUNT)
        """
        type_id = int(extension_type)
        for extension in self.extensions:
            if extension.type_id == type_id:
                return extension
        return None

    @property
    def transfer_fee_amount(self) -> TransferFeeAmount | None:
        """Decoded ``TRANSFER_FEE_AMOUNT`` extension, or None when absent."""
        return _decode_extension(
            self, parse_transfer_fee_amount, TokenExtensionType.TRANSFER_FEE_AMOUNT
        )

    @property
    def memo_transfer(self) -> MemoTransfer | None:
        """Decoded ``MEMO_TRANSFER`` extension, or None when absent."""
        return _decode_extension(
            self, parse_memo_transfer, TokenExtensionType.MEMO_TRANSFER
        )

    @property
    def cpi_guard(self) -> CpiGuard | None:
        """Decoded ``CPI_GUARD`` extension, or None when absent."""
        return _decode_extension(self, parse_cpi_guard, TokenExtensionType.CPI_GUARD)

    @property
    def transfer_hook_account(self) -> TransferHookAccount | None:
        """Decoded ``TRANSFER_HOOK_ACCOUNT`` extension, or None when absent."""
        return _decode_extension(
            self, parse_transfer_hook_account, TokenExtensionType.TRANSFER_HOOK_ACCOUNT
        )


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
    for ext_id in {int(ext) for ext in extensions}:
        if ext_id not in _EXTENSION_FIXED_LENGTHS:
            raise ValueError(
                f"Extension {ext_id} is variable-length; pass its size via variable_len_bytes"
            )
        size += 4 + _EXTENSION_FIXED_LENGTHS[ext_id]
    return _avoid_multisig_size(size + variable_len_bytes)


def get_account_len(
    extensions: Sequence[TokenExtensionType | int] = (),
) -> int:
    """Calculate the exact byte length of a Token-2022 Token Account with extensions."""
    if not extensions:
        return TOKEN_ACCOUNT_BASE_SIZE
    size = TOKEN_2022_TLV_OFFSET
    for ext_id in {int(ext) for ext in extensions}:
        if ext_id not in _EXTENSION_FIXED_LENGTHS:
            raise ValueError(f"Unknown or variable-length account extension: {ext_id}")
        size += 4 + _EXTENSION_FIXED_LENGTHS[ext_id]
    return _avoid_multisig_size(size)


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
    """Build Token-2022 ``InitializeTransferFeeConfig``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.TRANSFER_FEE_CONFIG])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        transfer_fee_config_authority: Key allowed to change the fee, or None.
        withdraw_withheld_authority: Key allowed to withdraw collected fees, or None.
        transfer_fee_basis_points: Fee rate in basis points, 0 to 10,000 (100 = 1%).
        maximum_fee: Fee cap per transfer in raw base units, not UI units. With 6
            decimals, 5_000_000 caps the fee at 5 tokens.

    Example:
        space = get_mint_len([TokenExtensionType.TRANSFER_FEE_CONFIG])
        rent = client.get_minimum_balance_for_rent_exemption(space)
        instructions = [
            create_account(payer, mint, rent, space, TOKEN_2022_PROGRAM_ID),
            initialize_transfer_fee_config(mint, payer, payer, 100, 5_000_000),
            initialize_mint2(
                mint, 6, payer, token_program_id=TOKEN_2022_PROGRAM_ID
            ),
        ]
        # Sign with both the payer and the mint keypair.
    """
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
    """Build Token-2022 ``InitializeMintCloseAuthority``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.MINT_CLOSE_AUTHORITY])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        close_authority: Key allowed to close the mint at zero supply, or None.

    Example:
        ix = initialize_mint_close_authority(mint, authority)
    """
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
    """Build Token-2022 ``InitializeDefaultAccountState``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.DEFAULT_ACCOUNT_STATE])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        state: State given to new token accounts. ``FROZEN`` needs a freeze authority.

    Example:
        ix = initialize_default_account_state(mint, TokenAccountState.FROZEN)
    """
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


def initialize_immutable_owner(
    account: PublicKeyLike,
    *,
    token_program_id: PublicKeyLike = TOKEN_2022_PROGRAM_ID,
) -> Instruction:
    """Build ``InitializeImmutableOwner`` (discriminant 22).

    Classic SPL Token accepts the instruction but stores nothing.

    Args:
        account: Token account being created, before ``InitializeAccount``.
        token_program_id: Token-2022 (default) or classic SPL Token program.

    Example:
        ix = initialize_immutable_owner(account, token_program_id=TOKEN_PROGRAM_ID)
    """
    return Instruction(
        keys=[AccountMeta(_as_public_key(account, "account"), False, True)],
        program_id=_token_program(token_program_id),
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
    """Build Token-2022 ``InitializeNonTransferableMint``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.NON_TRANSFERABLE])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.

    Example:
        ix = initialize_non_transferable_mint(mint)
    """
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, True)],
        program_id=TOKEN_2022_PROGRAM_ID,
        data=bytes((32,)),
    )


def initialize_permanent_delegate(
    mint: PublicKeyLike,
    delegate: PublicKeyLike,
) -> Instruction:
    """Build Token-2022 ``InitializePermanentDelegate``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.PERMANENT_DELEGATE])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        delegate: Key that may transfer or burn from every account of the mint.

    Example:
        ix = initialize_permanent_delegate(mint, delegate)
    """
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
    """Build Token-2022 ``InitializeInterestBearingMint``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.INTEREST_BEARING_CONFIG])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        rate_authority: Key allowed to change the rate, or None.
        rate: Yearly rate in basis points (100 = 1%); it may be negative.

    Example:
        ix = initialize_interest_bearing_mint(mint, authority, 500)
    """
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
    """Build Token-2022 ``InitializeTransferHook``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.TRANSFER_HOOK])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to change the hook program, or None.
        transfer_hook_program_id: Program called on each transfer, or None.

    Example:
        ix = initialize_transfer_hook(mint, authority, hook_program)
    """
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
    """Build Token-2022 ``InitializeMetadataPointer``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.METADATA_POINTER])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to change the pointer, or None.
        metadata_address: Account holding the metadata, usually the mint itself.

    Example:
        ix = initialize_metadata_pointer(mint, authority, mint)
    """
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
    """Build Token-2022 ``InitializePausableConfig``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.PAUSABLE])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to pause and resume the mint.

    Example:
        ix = initialize_pausable_config(mint, authority)
    """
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
# Token-2022 Extension Updates, Groups, Scaled Amounts & Account Utilities
#
# Confidential-transfer instructions are not provided: they need zero-knowledge
# proofs that this package does not generate. Their fixed-size mint configs can
# still be decoded with ``parse_confidential_transfer_mint`` and
# ``parse_confidential_transfer_fee_config``.
# ============================================================================


def initialize_group_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike | None,
    group_address: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``InitializeGroupPointer``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.GROUP_POINTER])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to change the pointer, or None to lock it.
        group_address: Account holding the group data, usually the mint itself.

    Example:
        ix = initialize_group_pointer(mint, authority, mint)
    """
    return _token_2022_instruction(
        [AccountMeta(_as_public_key(mint, "mint"), False, True)],
        bytes((40, 0))
        + _optional_key_bytes(authority, "authority")
        + _optional_key_bytes(group_address, "group_address"),
    )


def update_group_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    group_address: PublicKeyLike | None,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateGroupPointer``.

    Args:
        mint: Mint with the ``GROUP_POINTER`` extension.
        authority: Current group-pointer authority.
        group_address: New group account, or None to clear it.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = update_group_pointer(mint, authority, mint)
    """
    return _token_2022_instruction(
        _authority_keys(mint, "mint", authority, multisig_signers),
        bytes((40, 1)) + _optional_key_bytes(group_address, "group_address"),
    )


def initialize_group_member_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike | None,
    member_address: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``InitializeGroupMemberPointer``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.GROUP_MEMBER_POINTER])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to change the pointer, or None to lock it.
        member_address: Account holding the member data, usually the mint itself.

    Example:
        ix = initialize_group_member_pointer(mint, authority, mint)
    """
    return _token_2022_instruction(
        [AccountMeta(_as_public_key(mint, "mint"), False, True)],
        bytes((41, 0))
        + _optional_key_bytes(authority, "authority")
        + _optional_key_bytes(member_address, "member_address"),
    )


def update_group_member_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    member_address: PublicKeyLike | None,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateGroupMemberPointer``.

    Args:
        mint: Mint with the ``GROUP_MEMBER_POINTER`` extension.
        authority: Current member-pointer authority.
        member_address: New member account, or None to clear it.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = update_group_member_pointer(mint, authority, mint)
    """
    return _token_2022_instruction(
        _authority_keys(mint, "mint", authority, multisig_signers),
        bytes((41, 1)) + _optional_key_bytes(member_address, "member_address"),
    )


def update_metadata_pointer(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    metadata_address: PublicKeyLike | None,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateMetadataPointer``.

    Args:
        mint: Mint with the ``METADATA_POINTER`` extension.
        authority: Current metadata-pointer authority.
        metadata_address: New metadata account, or None to clear it.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = update_metadata_pointer(mint, authority, mint)
    """
    return _token_2022_instruction(
        _authority_keys(mint, "mint", authority, multisig_signers),
        bytes((39, 1)) + _optional_key_bytes(metadata_address, "metadata_address"),
    )


def update_transfer_hook(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    transfer_hook_program_id: PublicKeyLike | None,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateTransferHook``.

    Args:
        mint: Mint with the ``TRANSFER_HOOK`` extension.
        authority: Current transfer-hook authority.
        transfer_hook_program_id: New hook program, or None to disable the hook.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = update_transfer_hook(mint, authority, None)
    """
    return _token_2022_instruction(
        _authority_keys(mint, "mint", authority, multisig_signers),
        bytes((36, 1))
        + _optional_key_bytes(transfer_hook_program_id, "transfer_hook_program_id"),
    )


def set_transfer_fee(
    mint: PublicKeyLike,
    transfer_fee_config_authority: PublicKeyLike,
    transfer_fee_basis_points: int,
    maximum_fee: int,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``SetTransferFee``; the new fee applies two epochs later.

    Args:
        mint: Mint with the ``TRANSFER_FEE_CONFIG`` extension.
        transfer_fee_config_authority: Current fee-config authority.
        transfer_fee_basis_points: New fee rate, 0 to 10,000 (100 is 1%).
        maximum_fee: Fee cap in base units.
        multisig_signers: Signers when the authority is a token multisig.

    Example:
        ix = set_transfer_fee(mint, authority, 100, 5_000)
    """
    _check_basis_points(transfer_fee_basis_points)
    return _token_2022_instruction(
        _authority_keys(mint, "mint", transfer_fee_config_authority, multisig_signers),
        bytes((26, 5))
        + _PACK_U16(transfer_fee_basis_points)
        + _PACK_U64(_u64(maximum_fee, "maximum_fee")),
    )


def initialize_scaled_ui_amount(
    mint: PublicKeyLike,
    authority: PublicKeyLike | None,
    multiplier: float,
) -> Instruction:
    """Build Token-2022 ``InitializeScaledUiAmount``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.SCALED_UI_AMOUNT])``, listing every
    extension the mint uses.

    Args:
        mint: Mint being created.
        authority: Key allowed to change the multiplier, or None to lock it.
        multiplier: Positive factor applied to raw amounts for display.

    Example:
        ix = initialize_scaled_ui_amount(mint, authority, 1.5)
    """
    return _token_2022_instruction(
        [AccountMeta(_as_public_key(mint, "mint"), False, True)],
        bytes((43, 0))
        + _optional_key_bytes(authority, "authority")
        + _pack_multiplier(multiplier),
    )


def update_scaled_ui_amount_multiplier(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
    multiplier: float,
    effective_timestamp: int = 0,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``UpdateMultiplier`` for a scaled-UI-amount mint.

    Args:
        mint: Mint with the ``SCALED_UI_AMOUNT`` extension.
        authority: Current multiplier authority.
        multiplier: New positive factor.
        effective_timestamp: Unix time it takes effect; a past time means now.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = update_scaled_ui_amount_multiplier(mint, authority, 2.0)
    """
    return _token_2022_instruction(
        _authority_keys(mint, "mint", authority, multisig_signers),
        bytes((43, 1))
        + _pack_multiplier(multiplier)
        + _i64(effective_timestamp, "effective_timestamp").to_bytes(
            8, "little", signed=True
        ),
    )


def initialize_permissioned_burn(
    mint: PublicKeyLike,
    authority: PublicKeyLike,
) -> Instruction:
    """Build Token-2022 ``InitializePermissionedBurn``.

    Must come before ``initialize_mint2``, in the transaction that creates the mint.
    Size the account with ``get_mint_len([TokenExtensionType.PERMISSIONED_BURN])``, listing every
    extension the mint uses.

    Clusters running an older Token-2022 release reject this instruction.

    Args:
        mint: Mint being created.
        authority: Key that must co-sign every burn.

    Example:
        ix = initialize_permissioned_burn(mint, authority)
    """
    return _token_2022_instruction(
        [AccountMeta(_as_public_key(mint, "mint"), False, True)],
        bytes((46, 0)) + _as_public_key(authority, "authority")._bytes,
    )


def permissioned_burn(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    permissioned_burn_authority: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 permissioned ``Burn``, co-signed by the burn authority.

    Args:
        account: Token account to burn from.
        mint: Mint with the ``PERMISSIONED_BURN`` extension.
        permissioned_burn_authority: Burn authority configured on the mint.
        owner: Owner or delegate of ``account``.
        amount: Base units to burn.
        multisig_signers: Signers when ``owner`` is a token multisig.

    Example:
        ix = permissioned_burn(account, mint, authority, owner, 1_000)
    """
    return _token_2022_instruction(
        _permissioned_burn_keys(
            account, mint, permissioned_burn_authority, owner, multisig_signers
        ),
        bytes((46, 1)) + _PACK_U64(_u64(amount, "amount")),
    )


def permissioned_burn_checked(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    permissioned_burn_authority: PublicKeyLike,
    owner: PublicKeyLike,
    amount: int,
    decimals: int,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 permissioned ``BurnChecked``, verifying mint decimals.

    Args:
        account: Token account to burn from.
        mint: Mint with the ``PERMISSIONED_BURN`` extension.
        permissioned_burn_authority: Burn authority configured on the mint.
        owner: Owner or delegate of ``account``.
        amount: Base units to burn.
        decimals: Decimals of ``mint``.
        multisig_signers: Signers when ``owner`` is a token multisig.

    Example:
        ix = permissioned_burn_checked(account, mint, authority, owner, 1_000, 6)
    """
    _check_u8(decimals, "decimals")
    return _token_2022_instruction(
        _permissioned_burn_keys(
            account, mint, permissioned_burn_authority, owner, multisig_signers
        ),
        bytes((46, 2)) + _PACK_U64(_u64(amount, "amount")) + bytes((decimals,)),
    )


def initialize_token_group(
    mint: PublicKeyLike,
    mint_authority: PublicKeyLike,
    update_authority: PublicKeyLike | None,
    max_size: int,
    *,
    group: PublicKeyLike | None = None,
) -> Instruction:
    """Build Token-2022 ``InitializeGroup``, turning a mint into a group.

    The mint needs the ``GROUP_POINTER`` extension and enough lamports for the
    84 bytes this instruction adds to it.

    Args:
        mint: Initialized mint of the group.
        mint_authority: Mint authority, which signs.
        update_authority: Key allowed to change the group, or None to lock it.
        max_size: Maximum number of members.
        group: Account holding the group data; defaults to ``mint``.

    Example:
        ix = initialize_token_group(mint, authority, authority, 100)
    """
    mint_key = _as_public_key(mint, "mint")
    group_key = mint_key if group is None else _as_public_key(group, "group")
    return _token_2022_instruction(
        [
            AccountMeta(group_key, False, True),
            AccountMeta(mint_key, False, False),
            AccountMeta(_as_public_key(mint_authority, "mint_authority"), True, False),
        ],
        _GROUP_INIT_DISC
        + _optional_key_bytes(update_authority, "update_authority")
        + _PACK_U64(_u64(max_size, "max_size")),
    )


def update_token_group_max_size(
    group: PublicKeyLike,
    update_authority: PublicKeyLike,
    max_size: int,
) -> Instruction:
    """Build Token-2022 ``UpdateGroupMaxSize``.

    Args:
        group: Account holding the group data, usually the group mint.
        update_authority: Current group update authority.
        max_size: New maximum, no smaller than the current member count.

    Example:
        ix = update_token_group_max_size(mint, authority, 200)
    """
    return _token_2022_instruction(
        _authority_keys(group, "group", update_authority, ()),
        _GROUP_MAX_SIZE_DISC + _PACK_U64(_u64(max_size, "max_size")),
    )


def update_token_group_authority(
    group: PublicKeyLike,
    current_authority: PublicKeyLike,
    new_authority: PublicKeyLike | None,
) -> Instruction:
    """Build Token-2022 ``UpdateGroupAuthority``.

    Args:
        group: Account holding the group data, usually the group mint.
        current_authority: Current group update authority.
        new_authority: Replacement key, or None to lock the group.

    Example:
        ix = update_token_group_authority(mint, authority, None)
    """
    return _token_2022_instruction(
        _authority_keys(group, "group", current_authority, ()),
        _GROUP_AUTHORITY_DISC + _optional_key_bytes(new_authority, "new_authority"),
    )


def initialize_token_group_member(
    member_mint: PublicKeyLike,
    member_mint_authority: PublicKeyLike,
    group: PublicKeyLike,
    group_update_authority: PublicKeyLike,
    *,
    member: PublicKeyLike | None = None,
) -> Instruction:
    """Build Token-2022 ``InitializeMember``, adding a mint to a group.

    The member mint needs the ``GROUP_MEMBER_POINTER`` extension and enough
    lamports for the 76 bytes this instruction adds to it.

    Args:
        member_mint: Initialized mint joining the group.
        member_mint_authority: Mint authority of ``member_mint``, which signs.
        group: Account holding the group data, usually the group mint.
        group_update_authority: Update authority of the group, which signs.
        member: Account holding the member data; defaults to ``member_mint``.

    Example:
        ix = initialize_token_group_member(member_mint, authority, mint, authority)
    """
    mint_key = _as_public_key(member_mint, "member_mint")
    member_key = mint_key if member is None else _as_public_key(member, "member")
    return _token_2022_instruction(
        [
            AccountMeta(member_key, False, True),
            AccountMeta(mint_key, False, False),
            AccountMeta(
                _as_public_key(member_mint_authority, "member_mint_authority"),
                True,
                False,
            ),
            AccountMeta(_as_public_key(group, "group"), False, True),
            AccountMeta(
                _as_public_key(group_update_authority, "group_update_authority"),
                True,
                False,
            ),
        ],
        _MEMBER_INIT_DISC,
    )


def update_token_metadata_authority(
    metadata: PublicKeyLike,
    current_authority: PublicKeyLike,
    new_authority: PublicKeyLike | None,
) -> Instruction:
    """Build token-metadata ``UpdateAuthority``.

    Args:
        metadata: Account holding the metadata, usually the mint.
        current_authority: Current metadata update authority.
        new_authority: Replacement key, or None to make the metadata immutable.

    Example:
        ix = update_token_metadata_authority(mint, authority, None)
    """
    return _token_2022_instruction(
        _authority_keys(metadata, "metadata", current_authority, ()),
        _META_AUTHORITY_DISC + _optional_key_bytes(new_authority, "new_authority"),
    )


def emit_token_metadata(
    metadata: PublicKeyLike,
    start: int | None = None,
    end: int | None = None,
) -> Instruction:
    """Build token-metadata ``Emit``, which returns the metadata as return data.

    Simulate the transaction and read ``returnData``; nothing is written.

    Args:
        metadata: Account holding the metadata, usually the mint.
        start: First byte to return, or None for the beginning.
        end: End byte (exclusive), or None for the rest.

    Example:
        ix = emit_token_metadata(mint)
    """
    writer = BorshWriter().write_fixed_bytes(_META_EMIT_DISC)
    for offset in (start, end):
        writer.write_option(offset, BorshWriter.write_u64)
    return _token_2022_instruction(
        [AccountMeta(_as_public_key(metadata, "metadata"), False, False)],
        writer.to_bytes(),
    )


def reallocate(
    account: PublicKeyLike,
    payer: PublicKeyLike,
    owner: PublicKeyLike,
    extensions: Sequence[TokenExtensionType | int],
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``Reallocate`` to make room for account extensions.

    Send it before enabling an extension such as memo transfer on an account
    that was created without space for it.

    Args:
        account: Token account to grow.
        payer: Signer funding the extra rent.
        owner: Owner of ``account``.
        extensions: Account extension types to make room for.
        multisig_signers: Signers when ``owner`` is a token multisig.

    Example:
        ix = reallocate(account, payer, owner, [TokenExtensionType.MEMO_TRANSFER])
    """
    signer_keys = _validate_multisig_signers(multisig_signers)
    return _token_2022_instruction(
        [
            AccountMeta(_as_public_key(account, "account"), False, True),
            AccountMeta(_as_public_key(payer, "payer"), True, True),
            AccountMeta(SYSTEM_PROGRAM_ID, False, False),
            AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
            *(AccountMeta(s, True, False) for s in signer_keys),
        ],
        b"\x1d" + _extension_type_bytes(extensions),
    )


def create_native_mint(payer: PublicKeyLike) -> Instruction:
    """Build Token-2022 ``CreateNativeMint``, creating ``NATIVE_MINT_2022``.

    It succeeds once per cluster; public clusters may already have the mint.

    Args:
        payer: Signer funding the mint account.

    Example:
        ix = create_native_mint(payer)
    """
    return _token_2022_instruction(
        [
            AccountMeta(_as_public_key(payer, "payer"), True, True),
            AccountMeta(NATIVE_MINT_2022, False, True),
            AccountMeta(SYSTEM_PROGRAM_ID, False, False),
        ],
        b"\x1f",
    )


def withdraw_excess_lamports(
    source: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build Token-2022 ``WithdrawExcessLamports`` to recover SOL above rent.

    Args:
        source: Token-2022 mint, token account or multisig holding excess SOL.
        destination: Account receiving the lamports.
        authority: Mint authority or account owner; for a mint without a mint
            authority, the mint itself.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = withdraw_excess_lamports(mint, destination, authority)
    """
    return _token_2022_instruction(
        _transfer_authority_keys(source, destination, authority, multisig_signers),
        b"\x26",
    )


def unwrap_lamports(
    source: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    amount: int | None = None,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ``UnwrapLamports`` to turn wrapped SOL into SOL without closing.

    Clusters running older token program releases reject this instruction.

    Args:
        source: Wrapped-SOL token account.
        destination: Account receiving the lamports.
        authority: Owner or delegate of ``source``.
        amount: Lamports to unwrap, or None for the full balance.
        token_program_id: SPL Token or Token-2022 program.
        multisig_signers: Signers when ``authority`` is a token multisig.

    Example:
        ix = unwrap_lamports(account, destination, owner, 1_000_000)
    """
    data = b"\x2d\x00"
    if amount is not None:
        data = b"\x2d\x01" + _PACK_U64(_u64(amount, "amount"))
    return Instruction(
        keys=_transfer_authority_keys(source, destination, authority, multisig_signers),
        program_id=_token_program(token_program_id),
        data=data,
    )


def amount_to_ui_amount_instruction(
    mint: PublicKeyLike,
    amount: int,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``AmountToUiAmount``, which returns a UTF-8 string as return data.

    Simulate the transaction and read ``returnData``; nothing is written. The
    program applies interest and scaling at the current on-chain time.

    Args:
        mint: Mint of the amount.
        amount: Base units to convert.
        token_program_id: SPL Token or Token-2022 program that owns the mint.

    Example:
        ix = amount_to_ui_amount_instruction(mint, 1_500_000)
    """
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, False)],
        program_id=_token_program(token_program_id),
        data=b"\x17" + _PACK_U64(_u64(amount, "amount")),
    )


def ui_amount_to_amount_instruction(
    mint: PublicKeyLike,
    ui_amount: str,
    *,
    token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
) -> Instruction:
    """Build ``UiAmountToAmount``, which returns a little-endian u64.

    Simulate the transaction and read ``returnData``; nothing is written.

    Args:
        mint: Mint of the amount.
        ui_amount: Decimal text such as ``"1.5"``.
        token_program_id: SPL Token or Token-2022 program that owns the mint.

    Example:
        ix = ui_amount_to_amount_instruction(mint, "1.5")
    """
    if not isinstance(ui_amount, str):
        raise TypeError("ui_amount must be a string")
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, False)],
        program_id=_token_program(token_program_id),
        data=b"\x18" + ui_amount.encode("utf-8"),
    )


def get_account_data_size_instruction(
    mint: PublicKeyLike,
    extensions: Sequence[TokenExtensionType | int] = (),
    *,
    token_program_id: PublicKeyLike = TOKEN_2022_PROGRAM_ID,
) -> Instruction:
    """Build ``GetAccountDataSize``, which returns a little-endian u64.

    Simulate the transaction and read ``returnData`` to learn how many bytes a
    token account for ``mint`` needs, including extensions the mint requires.

    Args:
        mint: Mint the token account will hold.
        extensions: Additional account extensions to include.
        token_program_id: SPL Token or Token-2022 program that owns the mint.

    Example:
        ix = get_account_data_size_instruction(mint, [TokenExtensionType.CPI_GUARD])
    """
    return Instruction(
        keys=[AccountMeta(_as_public_key(mint, "mint"), False, False)],
        program_id=_token_program(token_program_id),
        data=b"\x15" + _extension_type_bytes(extensions),
    )


def recover_nested_with_token_programs(
    wallet_address: PublicKeyLike,
    owner_token_mint: PublicKeyLike,
    nested_token_mint: PublicKeyLike,
    owner_token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    nested_token_program_id: PublicKeyLike = TOKEN_PROGRAM_ID,
    *,
    multisig_signers: Sequence[PublicKeyLike] = (),
) -> Instruction:
    """Build ATA ``RecoverNested``, deriving every associated token address.

    Recovers tokens sent to an ATA that is owned by another ATA. Two different
    token programs, or a multisig wallet, need a recent ATA program release.

    Args:
        wallet_address: Wallet owning the outer ATA. It signs unless
            ``multisig_signers`` is given.
        owner_token_mint: Mint of the outer ATA.
        nested_token_mint: Mint of the tokens to recover.
        owner_token_program_id: Token program of ``owner_token_mint``.
        nested_token_program_id: Token program of ``nested_token_mint``.
        multisig_signers: Signers when the wallet is a token multisig.

    Example:
        ix = recover_nested_with_token_programs(
            owner, mint, nested_mint, TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID
        )
    """
    wallet = _as_public_key(wallet_address, "wallet_address")
    owner_mint = _as_public_key(owner_token_mint, "owner_token_mint")
    nested_mint = _as_public_key(nested_token_mint, "nested_token_mint")
    owner_program = _token_program(owner_token_program_id)
    nested_program = _token_program(nested_token_program_id)
    signer_keys = _validate_multisig_signers(multisig_signers)
    owner_ata = get_associated_token_address(wallet, owner_mint, owner_program)
    nested_ata = get_associated_token_address(owner_ata, nested_mint, nested_program)
    destination = get_associated_token_address(wallet, nested_mint, nested_program)
    keys = [
        AccountMeta(nested_ata, False, True),
        AccountMeta(nested_mint, False, False),
        AccountMeta(destination, False, True),
        AccountMeta(owner_ata, False, False),
        AccountMeta(owner_mint, False, False),
        AccountMeta(wallet, not signer_keys, True),
        AccountMeta(owner_program, False, False),
    ]
    if owner_program != nested_program or signer_keys:
        keys.append(AccountMeta(nested_program, False, False))
    keys.extend(AccountMeta(s, True, False) for s in signer_keys)
    return Instruction(keys, ASSOCIATED_TOKEN_PROGRAM_ID, b"\x02")


def calculate_pre_fee_amount(
    post_fee_amount: int,
    transfer_fee_basis_points: int,
    maximum_fee: int,
) -> int:
    """Return the smallest amount to send so the recipient nets ``post_fee_amount``.

    Args:
        post_fee_amount: Base units the recipient should receive.
        transfer_fee_basis_points: Fee rate, 0 to 10,000.
        maximum_fee: Fee cap in base units.

    Example:
        gross = calculate_pre_fee_amount(9_900, 100, 5_000)  # 10_000
    """
    post_fee_amount = _u64(post_fee_amount, "post_fee_amount")
    maximum_fee = _u64(maximum_fee, "maximum_fee")
    _check_basis_points(transfer_fee_basis_points)
    if transfer_fee_basis_points == 0 or post_fee_amount == 0:
        return post_fee_amount
    capped = post_fee_amount + maximum_fee
    if transfer_fee_basis_points == MAX_FEE_BASIS_POINTS:
        return _u64(capped, "pre-fee amount")
    denominator = MAX_FEE_BASIS_POINTS - transfer_fee_basis_points
    raw = -(-post_fee_amount * MAX_FEE_BASIS_POINTS // denominator)
    return _u64(min(raw, capped), "pre-fee amount")


def calculate_inverse_fee(
    post_fee_amount: int,
    transfer_fee_basis_points: int,
    maximum_fee: int,
) -> int:
    """Return the fee withheld when the recipient nets ``post_fee_amount``.

    Args:
        post_fee_amount: Base units the recipient should receive.
        transfer_fee_basis_points: Fee rate, 0 to 10,000.
        maximum_fee: Fee cap in base units.

    Example:
        fee = calculate_inverse_fee(9_900, 100, 5_000)  # 100
    """
    gross = calculate_pre_fee_amount(
        post_fee_amount, transfer_fee_basis_points, maximum_fee
    )
    return calculate_transfer_fee(gross, transfer_fee_basis_points, maximum_fee)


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
    if value == 0:
        return 0
    # Bound the magnitude first: huge exponents would overflow the decimal
    # context, and tiny ones would underflow to a silent zero.
    if value.adjusted() + decimals >= len(str(U64_MAX)):
        raise ValueError("amount in base units must fit in an unsigned 64-bit integer")
    if value.adjusted() + decimals < 0:
        raise ValueError(f"amount cannot contain more than {decimals} decimal places")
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
    raw = _extension_payload(data, TokenExtensionType.TRANSFER_FEE_CONFIG)
    if len(raw) != 108:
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
    raw = _extension_payload(data, TokenExtensionType.METADATA_POINTER)
    if len(raw) != 64:
        raise ValueError("MetadataPointer data must contain 64 bytes")
    return MetadataPointer(
        authority=_optional_nonzero_pubkey(raw[0:32]),
        metadata_address=_optional_nonzero_pubkey(raw[32:64]),
    )


def parse_token_metadata(data: bytes | TLVExtension) -> TokenMetadata:
    """Decode a Token-2022 ``TokenMetadata`` TLV payload."""
    raw = _extension_payload(data, TokenExtensionType.TOKEN_METADATA)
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


def parse_mint_close_authority(data: bytes | TLVExtension) -> MintCloseAuthority:
    """Decode a Token-2022 ``MINT_CLOSE_AUTHORITY`` payload (32 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.MINT_CLOSE_AUTHORITY)
        decoded = parse_mint_close_authority(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.MINT_CLOSE_AUTHORITY)
    return MintCloseAuthority(_optional_nonzero_pubkey(raw))


def parse_permanent_delegate(data: bytes | TLVExtension) -> PermanentDelegate:
    """Decode a Token-2022 ``PERMANENT_DELEGATE`` payload (32 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.PERMANENT_DELEGATE)
        decoded = parse_permanent_delegate(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.PERMANENT_DELEGATE)
    return PermanentDelegate(_optional_nonzero_pubkey(raw))


def parse_default_account_state(data: bytes | TLVExtension) -> DefaultAccountState:
    """Decode a Token-2022 ``DEFAULT_ACCOUNT_STATE`` payload (1 byte).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.DEFAULT_ACCOUNT_STATE)
        decoded = parse_default_account_state(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.DEFAULT_ACCOUNT_STATE)
    return DefaultAccountState(TokenAccountState(raw[0]))


def parse_interest_bearing_config(data: bytes | TLVExtension) -> InterestBearingConfig:
    """Decode a Token-2022 ``INTEREST_BEARING_CONFIG`` payload (52 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.INTEREST_BEARING_CONFIG)
        decoded = parse_interest_bearing_config(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.INTEREST_BEARING_CONFIG)
    return InterestBearingConfig(
        _optional_nonzero_pubkey(raw[:32]), *struct.unpack_from("<qhqh", raw, 32)
    )


def parse_transfer_hook(data: bytes | TLVExtension) -> TransferHook:
    """Decode a Token-2022 ``TRANSFER_HOOK`` payload (64 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.TRANSFER_HOOK)
        decoded = parse_transfer_hook(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.TRANSFER_HOOK)
    return TransferHook(
        _optional_nonzero_pubkey(raw[:32]), _optional_nonzero_pubkey(raw[32:])
    )


def parse_transfer_hook_account(data: bytes | TLVExtension) -> TransferHookAccount:
    """Decode a Token-2022 ``TRANSFER_HOOK_ACCOUNT`` payload (1 byte).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = account_state.get_extension(TokenExtensionType.TRANSFER_HOOK_ACCOUNT)
        decoded = parse_transfer_hook_account(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.TRANSFER_HOOK_ACCOUNT)
    return TransferHookAccount(_flag(raw[0]))


def parse_pausable_config(data: bytes | TLVExtension) -> PausableConfig:
    """Decode a Token-2022 ``PAUSABLE`` payload (33 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.PAUSABLE)
        decoded = parse_pausable_config(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.PAUSABLE)
    return PausableConfig(_optional_nonzero_pubkey(raw[:32]), _flag(raw[32]))


def parse_group_pointer(data: bytes | TLVExtension) -> GroupPointer:
    """Decode a Token-2022 ``GROUP_POINTER`` payload (64 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.GROUP_POINTER)
        decoded = parse_group_pointer(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.GROUP_POINTER)
    return GroupPointer(
        _optional_nonzero_pubkey(raw[:32]), _optional_nonzero_pubkey(raw[32:])
    )


def parse_group_member_pointer(data: bytes | TLVExtension) -> GroupMemberPointer:
    """Decode a Token-2022 ``GROUP_MEMBER_POINTER`` payload (64 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.GROUP_MEMBER_POINTER)
        decoded = parse_group_member_pointer(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.GROUP_MEMBER_POINTER)
    return GroupMemberPointer(
        _optional_nonzero_pubkey(raw[:32]), _optional_nonzero_pubkey(raw[32:])
    )


def parse_token_group(data: bytes | TLVExtension) -> TokenGroup:
    """Decode a Token-2022 ``TOKEN_GROUP`` payload (80 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.TOKEN_GROUP)
        decoded = parse_token_group(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.TOKEN_GROUP)
    return TokenGroup(
        _optional_nonzero_pubkey(raw[:32]),
        PublicKey._from_trusted_bytes(raw[32:64]),
        *struct.unpack_from("<QQ", raw, 64),
    )


def parse_token_group_member(data: bytes | TLVExtension) -> TokenGroupMember:
    """Decode a Token-2022 ``TOKEN_GROUP_MEMBER`` payload (72 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.TOKEN_GROUP_MEMBER)
        decoded = parse_token_group_member(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.TOKEN_GROUP_MEMBER)
    return TokenGroupMember(
        PublicKey._from_trusted_bytes(raw[:32]),
        PublicKey._from_trusted_bytes(raw[32:64]),
        int.from_bytes(raw[64:], "little"),
    )


def parse_scaled_ui_amount_config(data: bytes | TLVExtension) -> ScaledUiAmountConfig:
    """Decode a Token-2022 ``SCALED_UI_AMOUNT`` payload (56 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.SCALED_UI_AMOUNT)
        decoded = parse_scaled_ui_amount_config(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.SCALED_UI_AMOUNT)
    return ScaledUiAmountConfig(
        _optional_nonzero_pubkey(raw[:32]), *struct.unpack_from("<dqd", raw, 32)
    )


def parse_permissioned_burn_config(
    data: bytes | TLVExtension,
) -> PermissionedBurnConfig:
    """Decode a Token-2022 ``PERMISSIONED_BURN`` payload (32 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.PERMISSIONED_BURN)
        decoded = parse_permissioned_burn_config(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.PERMISSIONED_BURN)
    return PermissionedBurnConfig(_optional_nonzero_pubkey(raw))


def parse_transfer_fee_amount(data: bytes | TLVExtension) -> TransferFeeAmount:
    """Decode a Token-2022 ``TRANSFER_FEE_AMOUNT`` payload (8 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = account_state.get_extension(TokenExtensionType.TRANSFER_FEE_AMOUNT)
        decoded = parse_transfer_fee_amount(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.TRANSFER_FEE_AMOUNT)
    return TransferFeeAmount(int.from_bytes(raw, "little"))


def parse_cpi_guard(data: bytes | TLVExtension) -> CpiGuard:
    """Decode a Token-2022 ``CPI_GUARD`` payload (1 byte).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = account_state.get_extension(TokenExtensionType.CPI_GUARD)
        decoded = parse_cpi_guard(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.CPI_GUARD)
    return CpiGuard(_flag(raw[0]))


def parse_memo_transfer(data: bytes | TLVExtension) -> MemoTransfer:
    """Decode a Token-2022 ``MEMO_TRANSFER`` payload (1 byte).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = account_state.get_extension(TokenExtensionType.MEMO_TRANSFER)
        decoded = parse_memo_transfer(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.MEMO_TRANSFER)
    return MemoTransfer(_flag(raw[0]))


def parse_confidential_transfer_mint(
    data: bytes | TLVExtension,
) -> ConfidentialTransferMint:
    """Decode a Token-2022 ``CONFIDENTIAL_TRANSFER_MINT`` payload (65 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.CONFIDENTIAL_TRANSFER_MINT)
        decoded = parse_confidential_transfer_mint(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.CONFIDENTIAL_TRANSFER_MINT)
    return ConfidentialTransferMint(
        _optional_nonzero_pubkey(raw[:32]),
        _flag(raw[32]),
        raw[33:] if any(raw[33:]) else None,
    )


def parse_confidential_transfer_fee_config(
    data: bytes | TLVExtension,
) -> ConfidentialTransferFeeConfig:
    """Decode a Token-2022 ``CONFIDENTIAL_TRANSFER_FEE_CONFIG`` payload (129 bytes).

    Args:
        data: Raw payload, or the record from ``get_extension``.

    Example:
        extension = mint_state.get_extension(TokenExtensionType.CONFIDENTIAL_TRANSFER_FEE_CONFIG)
        decoded = parse_confidential_transfer_fee_config(extension) if extension else None
    """
    raw = _fixed_payload(data, TokenExtensionType.CONFIDENTIAL_TRANSFER_FEE_CONFIG)
    return ConfidentialTransferFeeConfig(
        _optional_nonzero_pubkey(raw[:32]), raw[32:64], _flag(raw[64]), raw[65:]
    )


def parse_extension(
    extension: TLVExtension,
) -> (
    TransferFeeConfig
    | MetadataPointer
    | TokenMetadata
    | ExtensionMarker
    | MintCloseAuthority
    | PermanentDelegate
    | DefaultAccountState
    | InterestBearingConfig
    | TransferHook
    | TransferHookAccount
    | PausableConfig
    | GroupPointer
    | GroupMemberPointer
    | TokenGroup
    | TokenGroupMember
    | ScaledUiAmountConfig
    | PermissionedBurnConfig
    | TransferFeeAmount
    | CpiGuard
    | MemoTransfer
    | ConfidentialTransferMint
    | ConfidentialTransferFeeConfig
):
    """Decode any supported Token-2022 extension into its typed dataclass.

    Data-free extensions return an :class:`ExtensionMarker`. Encrypted account
    state and unknown types raise :class:`UnsupportedTokenExtensionError`.

    Args:
        extension: Record from ``TokenMint.extensions`` or ``TokenAccount.extensions``.

    Example:
        decoded = [parse_extension(extension) for extension in mint_state.extensions]
    """
    extension_type = extension.extension_type
    if extension_type in _MARKER_EXTENSIONS:
        _fixed_payload(extension, extension_type)
        return ExtensionMarker(extension_type)
    decoder = _EXTENSION_DECODERS.get(extension.type_id)
    if decoder is None:
        raise UnsupportedTokenExtensionError(
            f"No decoder for Token-2022 extension type {extension.type_id}"
        )
    return decoder(extension)


_MARKER_EXTENSIONS = frozenset(
    {
        TokenExtensionType.IMMUTABLE_OWNER,
        TokenExtensionType.NON_TRANSFERABLE,
        TokenExtensionType.NON_TRANSFERABLE_ACCOUNT,
        TokenExtensionType.PAUSABLE_ACCOUNT,
    }
)
_EXTENSION_DECODERS: dict[int, Callable[[TLVExtension], Any]] = {
    TokenExtensionType.TRANSFER_FEE_CONFIG: parse_transfer_fee_config,
    TokenExtensionType.METADATA_POINTER: parse_metadata_pointer,
    TokenExtensionType.TOKEN_METADATA: parse_token_metadata,
    TokenExtensionType.MINT_CLOSE_AUTHORITY: parse_mint_close_authority,
    TokenExtensionType.PERMANENT_DELEGATE: parse_permanent_delegate,
    TokenExtensionType.DEFAULT_ACCOUNT_STATE: parse_default_account_state,
    TokenExtensionType.INTEREST_BEARING_CONFIG: parse_interest_bearing_config,
    TokenExtensionType.TRANSFER_HOOK: parse_transfer_hook,
    TokenExtensionType.TRANSFER_HOOK_ACCOUNT: parse_transfer_hook_account,
    TokenExtensionType.PAUSABLE: parse_pausable_config,
    TokenExtensionType.GROUP_POINTER: parse_group_pointer,
    TokenExtensionType.GROUP_MEMBER_POINTER: parse_group_member_pointer,
    TokenExtensionType.TOKEN_GROUP: parse_token_group,
    TokenExtensionType.TOKEN_GROUP_MEMBER: parse_token_group_member,
    TokenExtensionType.SCALED_UI_AMOUNT: parse_scaled_ui_amount_config,
    TokenExtensionType.PERMISSIONED_BURN: parse_permissioned_burn_config,
    TokenExtensionType.TRANSFER_FEE_AMOUNT: parse_transfer_fee_amount,
    TokenExtensionType.CPI_GUARD: parse_cpi_guard,
    TokenExtensionType.MEMO_TRANSFER: parse_memo_transfer,
    TokenExtensionType.CONFIDENTIAL_TRANSFER_MINT: parse_confidential_transfer_mint,
    TokenExtensionType.CONFIDENTIAL_TRANSFER_FEE_CONFIG: parse_confidential_transfer_fee_config,
}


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
    # Multisig signer keys are arbitrary, so a multisig could otherwise be crafted
    # to decode as a token account. Token-2022 never sizes a mint or account to 355.
    if len(raw) == MULTISIG_SIZE:
        raise ValueError("Token-2022 multisig data is not a mint or token account")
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


def _avoid_multisig_size(size: int) -> int:
    """Pad by one empty TLV type when an account would be sized like a multisig."""
    return size + 2 if size == MULTISIG_SIZE else size


def _extension_payload(
    data: bytes | TLVExtension, expected: TokenExtensionType
) -> bytes:
    if not isinstance(data, TLVExtension):
        return bytes(data)
    if data.type_id != expected:
        raise ValueError(
            f"Expected Token-2022 extension {expected.name}, got type {data.type_id}"
        )
    return data.data


def _decode_extension(
    state: TokenMint | TokenAccount,
    decoder: Callable[[TLVExtension], T],
    extension_type: TokenExtensionType,
) -> T | None:
    extension = state.get_extension(extension_type)
    return None if extension is None else decoder(extension)


def _fixed_payload(data: bytes | TLVExtension, expected: TokenExtensionType) -> bytes:
    raw = _extension_payload(data, expected)
    length = _EXTENSION_FIXED_LENGTHS[expected]
    if len(raw) != length:
        raise ValueError(f"{expected.name} data must contain exactly {length} bytes")
    return raw


def _flag(value: int) -> bool:
    if value not in (0, 1):
        raise ValueError(f"Invalid Token-2022 boolean byte: {value}")
    return value == 1


def _token_2022_instruction(keys: list[AccountMeta], data: bytes) -> Instruction:
    return Instruction(keys=keys, program_id=TOKEN_2022_PROGRAM_ID, data=data)


def _authority_keys(
    account: PublicKeyLike,
    field: str,
    authority: PublicKeyLike,
    multisig_signers: Sequence[PublicKeyLike],
) -> list[AccountMeta]:
    signer_keys = _validate_multisig_signers(multisig_signers)
    return [
        AccountMeta(_as_public_key(account, field), False, True),
        AccountMeta(_as_public_key(authority, "authority"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]


def _transfer_authority_keys(
    source: PublicKeyLike,
    destination: PublicKeyLike,
    authority: PublicKeyLike,
    multisig_signers: Sequence[PublicKeyLike],
) -> list[AccountMeta]:
    return [
        AccountMeta(_as_public_key(source, "source"), False, True),
        *_authority_keys(destination, "destination", authority, multisig_signers),
    ]


def _permissioned_burn_keys(
    account: PublicKeyLike,
    mint: PublicKeyLike,
    burn_authority: PublicKeyLike,
    owner: PublicKeyLike,
    multisig_signers: Sequence[PublicKeyLike],
) -> list[AccountMeta]:
    signer_keys = _validate_multisig_signers(multisig_signers)
    return [
        AccountMeta(_as_public_key(account, "account"), False, True),
        AccountMeta(_as_public_key(mint, "mint"), False, True),
        AccountMeta(
            _as_public_key(burn_authority, "permissioned_burn_authority"), True, False
        ),
        AccountMeta(_as_public_key(owner, "owner"), not signer_keys, False),
        *(AccountMeta(s, True, False) for s in signer_keys),
    ]


def _optional_key_bytes(value: PublicKeyLike | None, field: str) -> bytes:
    return _ZERO_PUBKEY_BYTES if value is None else _as_public_key(value, field)._bytes


def _extension_type_bytes(extensions: Sequence[TokenExtensionType | int]) -> bytes:
    type_ids = [int(extension) for extension in extensions]
    if not all(0 <= type_id <= U16_MAX for type_id in type_ids):
        raise ValueError("extension types must fit in an unsigned 16-bit integer")
    return b"".join(_PACK_U16(type_id) for type_id in type_ids)


def _pack_multiplier(multiplier: float) -> bytes:
    if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)):
        raise TypeError("multiplier must be a number")
    value = float(multiplier)
    # The program rejects zero, negative, subnormal and non-finite multipliers.
    if not sys.float_info.min <= value <= sys.float_info.max:
        raise ValueError("multiplier must be a positive, normal, finite number")
    return struct.pack("<d", value)


# The helpers below repeat the program's float operations in the same order, so
# results match it digit for digit.


def _float_power_of_ten(exponent: int) -> float:
    if exponent == 0:
        return 1.0
    base = 10.0
    while not exponent & 1:
        base *= base
        exponent >>= 1
    result = base
    while exponent > 1:
        exponent >>= 1
        base *= base
        if exponent & 1:
            result *= base
    return result


def _interest_growth(rate_basis_points: int, seconds: int) -> float:
    exponent = float(rate_basis_points * seconds) / _SECONDS_PER_YEAR / 10_000.0
    try:
        return math.exp(exponent)
    except OverflowError:
        return math.inf


def _format_ui_amount(value: float, decimals: int) -> str:
    text = "NaN" if math.isnan(value) else f"{value:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if decimals else text


def _divide_ui_amount(ui_amount: str, scale: float) -> float:
    if not isinstance(ui_amount, str):
        raise TypeError("ui_amount must be a string")
    if not _UI_AMOUNT_PATTERN.fullmatch(ui_amount):
        raise ValueError("ui_amount must be a decimal number")
    value = float(ui_amount) / scale if scale else math.nan
    if not 0 <= value <= float(U64_MAX):
        raise ValueError("ui_amount must fit in unsigned 64-bit base units")
    return value


def _check_basis_points(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("transfer_fee_basis_points must be an integer")
    if not 0 <= value <= MAX_FEE_BASIS_POINTS:
        raise ValueError(
            f"transfer_fee_basis_points must be between 0 and {MAX_FEE_BASIS_POINTS}"
        )


def _i64(value: int, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{field} must be an integer")
    if not -(1 << 63) <= value < 1 << 63:
        raise ValueError(f"{field} must fit in a signed 64-bit integer")
    return value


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
    "ConfidentialTransferFeeConfig",
    "ConfidentialTransferMint",
    "CpiGuard",
    "DefaultAccountState",
    "ExtensionMarker",
    "GroupMemberPointer",
    "GroupPointer",
    "InterestBearingConfig",
    "MemoTransfer",
    "MetadataPointer",
    "MintCloseAuthority",
    "PausableConfig",
    "PermanentDelegate",
    "PermissionedBurnConfig",
    "ScaledUiAmountConfig",
    "TLVExtension",
    "TokenAccount",
    "TokenAccountState",
    "TokenAccountType",
    "TokenExtensionType",
    "TokenGroup",
    "TokenGroupMember",
    "TokenMetadata",
    "TokenMint",
    "TransferFee",
    "TransferFeeAmount",
    "TransferFeeConfig",
    "TransferHook",
    "TransferHookAccount",
    "UnsupportedTokenExtensionError",
    "amount_to_ui_amount_instruction",
    "approve",
    "approve_checked",
    "burn",
    "burn_checked",
    "calculate_inverse_fee",
    "calculate_pre_fee_amount",
    "calculate_transfer_fee",
    "close_account",
    "create_associated_token_account",
    "create_native_mint",
    "create_transfer_checked_instruction",
    "disable_cpi_guard",
    "disable_required_memo_transfers",
    "emit_token_metadata",
    "enable_cpi_guard",
    "enable_required_memo_transfers",
    "ensure_transfer_extensions_supported",
    "freeze_account",
    "get_account_data_size_instruction",
    "get_account_len",
    "get_associated_token_address",
    "get_associated_token_address_and_bump",
    "get_mint_len",
    "harvest_withheld_tokens_to_mint",
    "initialize_account",
    "initialize_account2",
    "initialize_account3",
    "initialize_default_account_state",
    "initialize_group_member_pointer",
    "initialize_group_pointer",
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
    "initialize_permissioned_burn",
    "initialize_scaled_ui_amount",
    "initialize_token_group",
    "initialize_token_group_member",
    "initialize_token_metadata",
    "initialize_transfer_fee_config",
    "initialize_transfer_hook",
    "mint_to",
    "mint_to_checked",
    "parse_confidential_transfer_fee_config",
    "parse_confidential_transfer_mint",
    "parse_cpi_guard",
    "parse_default_account_state",
    "parse_extension",
    "parse_group_member_pointer",
    "parse_group_pointer",
    "parse_interest_bearing_config",
    "parse_memo_transfer",
    "parse_metadata_pointer",
    "parse_mint",
    "parse_mint_close_authority",
    "parse_pausable_config",
    "parse_permanent_delegate",
    "parse_permissioned_burn_config",
    "parse_scaled_ui_amount_config",
    "parse_tlv_extensions",
    "parse_token_account",
    "parse_token_group",
    "parse_token_group_member",
    "parse_token_metadata",
    "parse_transfer_fee_amount",
    "parse_transfer_fee_config",
    "parse_transfer_hook",
    "parse_transfer_hook_account",
    "pause_mint",
    "permissioned_burn",
    "permissioned_burn_checked",
    "reallocate",
    "recover_nested_associated_token_account",
    "recover_nested_with_token_programs",
    "remove_token_metadata_key",
    "resume_mint",
    "revoke",
    "set_authority",
    "set_transfer_fee",
    "sync_native",
    "thaw_account",
    "token_amount_to_base_units",
    "transfer",
    "transfer_checked",
    "transfer_checked_with_fee",
    "ui_amount_to_amount_instruction",
    "unwrap_lamports",
    "update_default_account_state",
    "update_group_member_pointer",
    "update_group_pointer",
    "update_interest_bearing_mint_rate",
    "update_metadata_pointer",
    "update_scaled_ui_amount_multiplier",
    "update_token_group_authority",
    "update_token_group_max_size",
    "update_token_metadata_authority",
    "update_token_metadata_field",
    "update_transfer_hook",
    "withdraw_excess_lamports",
    "withdraw_withheld_tokens_from_accounts",
    "withdraw_withheld_tokens_from_mint",
]
