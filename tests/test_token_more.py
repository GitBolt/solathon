"""Wire-format, decoder and on-chain tests for the extended program coverage.

``VECTORS`` holds the program, account metas and data emitted by the compiled Rust
interface crates (spl-token-2022-interface 4.0.0, spl-token-group-interface 0.7.2,
spl-token-metadata-interface 1.0.1, spl-associated-token-account-interface 3.0.0,
solana-system-interface 3.3.0 and solana-stake-interface 1.2.1) for equal inputs.

Metas are written ``<key>+<flags>`` where key ``N`` is ``bytes(range(N, N + 32))``
and the flags are ``s`` (signer) and ``w`` (writable). ``{N}`` in the data stands for
the same key and ``{0}`` for 32 zero bytes.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import subprocess
import time
from types import SimpleNamespace

import pytest

from solathon import Client, Keypair, PublicKey, Transaction, programs, token
from solathon.borsh import BorshReader, BorshWriter
from solathon.core import instructions as system
from solathon.core.instructions import Instruction
from solathon.core.layouts import (
    SYSTEM_PROGRAM_ID,
    SYSVAR_CLOCK_ID,
    SYSVAR_RECENT_BLOCKHASHES_ID,
    SYSVAR_RENT_ID,
)
from solathon.programs import (
    STAKE_ACCOUNT_LENGTH,
    STAKE_PROGRAM_ID,
    Authorized,
    StakeAuthorize,
    StakeStateType,
    parse_stake_state,
)
from solathon.token import (
    ASSOCIATED_TOKEN_PROGRAM_ID,
    NATIVE_MINT_2022,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    InterestBearingConfig,
    ScaledUiAmountConfig,
    TLVExtension,
    TransferFee,
    TransferFeeConfig,
    get_associated_token_address,
    get_mint_len,
    parse_extension,
)
from solathon.token import TokenExtensionType as Ext
from solathon.utils import RPCRequestError


def pk(start: int) -> PublicKey:
    return PublicKey(bytes(range(start, start + 32)))


A, B, C, D, E = (pk(n) for n in range(1, 6))
SIGNERS = {"multisig_signers": [pk(6), pk(7)]}
T22 = {"token_program_id": TOKEN_2022_PROGRAM_ID}
NAMED_KEYS = {
    "ata": ASSOCIATED_TOKEN_PROGRAM_ID,
    "blockhashes": SYSVAR_RECENT_BLOCKHASHES_ID,
    "clock": SYSVAR_CLOCK_ID,
    "rent": SYSVAR_RENT_ID,
    "spl": TOKEN_PROGRAM_ID,
    "stake": STAKE_PROGRAM_ID,
    "sys": SYSTEM_PROGRAM_ID,
    "t22": TOKEN_2022_PROGRAM_ID,
}

# fmt: off
VECTORS = {
    "set_transfer_fee": ("t22", "1+w 2+s", "1a05fa000000000000010000"),
    "reallocate": ("t22", "1+w 2+sw sys 3+s", "1d08000b00"),
    "withdraw_excess_lamports": ("t22", "1+w 2+w 3+s", "26"),
    "unwrap_lamports": ("t22", "1+w 2+w 3+s", "2d01e803000000000000"),
    "transfer_hook_update": ("t22", "1+w 2+s", "2401{3}"),
    "transfer_hook_update_none": ("t22", "1+w 2+s", "2401{0}"),
    "metadata_pointer_update": ("t22", "1+w 2+s", "2701{3}"),
    "group_pointer_update": ("t22", "1+w 2+s", "2801{3}"),
    "group_member_pointer_update": ("t22", "1+w 2+s", "2901{0}"),
    "scaled_update": ("t22", "1+w 2+s", "2b01000000000000f43ff9ffffffffffffff"),
    "permissioned_burn": ("t22", "1+w 2+w 3+s 4+s", "2e01e803000000000000"),
    "permissioned_burn_checked": ("t22", "1+w 2+w 3+s 4+s", "2e02e80300000000000006"),
    "recover_nested_cross": ("ata", "83ZwRuAmKtWD4fgTXANHUCnusVnHssZQdxuwtGdXpx1R+w 3 2oiYQQmHvFKGFd4wxavTcMGUoiFJnANrRGCvHBhWn37k+w BGCGP69abqve5BEUcwzpTcAf98rEdcrpAHDWzATp9npx 2 1+sw spl t22", "02"),
    "set_transfer_fee_ms": ("t22", "1+w 2 6+s 7+s", "1a05fa000000000000010000"),
    "reallocate_ms": ("t22", "1+w 2+sw sys 3 6+s 7+s", "1d08000b00"),
    "withdraw_excess_lamports_ms": ("t22", "1+w 2+w 3 6+s 7+s", "26"),
    "unwrap_lamports_ms": ("t22", "1+w 2+w 3 6+s 7+s", "2d01e803000000000000"),
    "transfer_hook_update_ms": ("t22", "1+w 2 6+s 7+s", "2401{3}"),
    "transfer_hook_update_none_ms": ("t22", "1+w 2 6+s 7+s", "2401{0}"),
    "metadata_pointer_update_ms": ("t22", "1+w 2 6+s 7+s", "2701{3}"),
    "group_pointer_update_ms": ("t22", "1+w 2 6+s 7+s", "2801{3}"),
    "group_member_pointer_update_ms": ("t22", "1+w 2 6+s 7+s", "2901{0}"),
    "scaled_update_ms": ("t22", "1+w 2 6+s 7+s", "2b01000000000000f43ff9ffffffffffffff"),
    "permissioned_burn_ms": ("t22", "1+w 2+w 3+s 4 6+s 7+s", "2e01e803000000000000"),
    "permissioned_burn_checked_ms": ("t22", "1+w 2+w 3+s 4 6+s 7+s", "2e02e80300000000000006"),
    "recover_nested_cross_ms": ("ata", "83ZwRuAmKtWD4fgTXANHUCnusVnHssZQdxuwtGdXpx1R+w 3 2oiYQQmHvFKGFd4wxavTcMGUoiFJnANrRGCvHBhWn37k+w BGCGP69abqve5BEUcwzpTcAf98rEdcrpAHDWzATp9npx 2 1+w spl t22 6+s 7+s", "02"),
    "unwrap_lamports_all": ("t22", "1+w 2+w 3+s", "2d00"),
    "recover_nested_same": ("ata", "Dr2sdabBV8M3uxuwZA31tqupw2r7b4eob6guwghQdtn6+w 3 2oiYQQmHvFKGFd4wxavTcMGUoiFJnANrRGCvHBhWn37k+w 4gvHVgWhqV6BcfwhmBRCc2VjW9m1R13zrQbbCUqm4FUC 2 1+sw t22", "02"),
    "recover_nested_same_ms": ("ata", "Dr2sdabBV8M3uxuwZA31tqupw2r7b4eob6guwghQdtn6+w 3 2oiYQQmHvFKGFd4wxavTcMGUoiFJnANrRGCvHBhWn37k+w 4gvHVgWhqV6BcfwhmBRCc2VjW9m1R13zrQbbCUqm4FUC 2 1+w t22 t22 6+s 7+s", "02"),
    "create_native_mint": ("t22", "1+sw 9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP+w sys", "1f"),
    "amount_to_ui": ("t22", "1", "17e803000000000000"),
    "ui_to_amount": ("t22", "1", "18312e3235"),
    "get_account_data_size": ("t22", "1", "150700"),
    "immutable_owner_classic": ("spl", "1+w", "16"),
    "set_authority_burn": ("t22", "1+w 2+s", "061101{3}"),
    "group_pointer_init": ("t22", "1+w", "2800{2}{0}"),
    "group_member_pointer_init": ("t22", "1+w", "29{0}00{2}"),
    "scaled_init": ("t22", "1+w", "2b00{2}000000000000e03f"),
    "permissioned_burn_init": ("t22", "1+w", "2e00{2}"),
    "group_init": ("t22", "1+w 2 3+s", "79716c2736330004{4}4d00000000000000"),
    "group_max": ("t22", "1+w 2+s", "6c25ab8ff81e126e4d00000000000000"),
    "group_auth": ("t22", "1+w 2+s", "a1695801edddd8cb{3}"),
    "group_auth_none": ("t22", "1+w 2+s", "a1695801edddd8cb{0}"),
    "member_init": ("t22", "1+w 2 3+s 4+w 5+s", "9820deb0dfed7486"),
    "metadata_auth": ("t22", "1+w 2+s", "d7e4a6e45464567b{3}"),
    "metadata_auth_none": ("t22", "1+w 2+s", "d7e4a6e45464567b{0}"),
    "metadata_emit": ("t22", "1", "faa6b4fa0d0cb84601030000000000000000"),
    "nonce_seed0": ("sys", "1+sw 2+w 3+s", "03000000{3}040000000000000073656564e8030000000000005{0}000000000000000"),
    "nonce_seed1": ("sys", "2+w blockhashes rent", "06000000{4}"),
    "transfer_many0": ("sys", "1+sw 2+w", "020000000100000000000000"),
    "transfer_many1": ("sys", "1+sw 3+w", "020000000200000000000000"),
    "lockup": ("stake", "1+w 2+s", "0600000001fbffffffffffffff0001{3}"),
    "lockup_all": ("stake", "1+w 2+s", "060000000001090000000000000000"),
    "lockup_checked": ("stake", "1+w 2+s 3+s", "0c00000001fbffffffffffffff00"),
    "lockup_checked_nocust": ("stake", "1+w 2+s", "0c00000000010900000000000000"),
    "init_checked": ("stake", "1+w rent 2 3+s", "09000000"),
    "auth_checked": ("stake", "1+w clock 2+s 3+s", "0a00000001000000"),
    "auth_checked_cust": ("stake", "1+w clock 2+s 3+s 4+s", "0a00000001000000"),
    "auth_seed": ("stake", "1+w 2+s clock", "08000000{4}01000000030000000000000073c3a9{3}"),
    "auth_checked_seed": ("stake", "1+w 2+s clock 4+s", "0b00000001000000030000000000000073c3a9{3}"),
    "auth_seed_cust": ("stake", "1+w 2+s clock 5+s", "08000000{4}01000000030000000000000073c3a9{3}"),
    "auth_checked_seed_cust": ("stake", "1+w 2+s clock 4+s 5+s", "0b00000001000000030000000000000073c3a9{3}"),
    "min_delegation": ("stake", "", "0d000000"),
    "deactivate_delinquent": ("stake", "1+w 2 3", "0e000000"),
    "move_stake": ("stake", "1+w 2+w 3+s", "10000000e803000000000000"),
    "move_lamports": ("stake", "1+w 2+w 3+s", "11000000e803000000000000"),
}
# fmt: on

WITHDRAWER = StakeAuthorize.WITHDRAWER
WITH_MULTISIG = {
    "set_transfer_fee": lambda **kw: token.set_transfer_fee(A, B, 250, 1 << 40, **kw),
    "reallocate": lambda **kw: token.reallocate(
        A, B, C, [Ext.MEMO_TRANSFER, Ext.CPI_GUARD], **kw
    ),
    "withdraw_excess_lamports": lambda **kw: token.withdraw_excess_lamports(
        A, B, C, **kw
    ),
    "unwrap_lamports": lambda **kw: token.unwrap_lamports(A, B, C, 1000, **T22, **kw),
    "transfer_hook_update": lambda **kw: token.update_transfer_hook(A, B, C, **kw),
    "transfer_hook_update_none": lambda **kw: token.update_transfer_hook(
        A, B, None, **kw
    ),
    "metadata_pointer_update": lambda **kw: token.update_metadata_pointer(
        A, B, C, **kw
    ),
    "group_pointer_update": lambda **kw: token.update_group_pointer(A, B, C, **kw),
    "group_member_pointer_update": lambda **kw: token.update_group_member_pointer(
        A, B, None, **kw
    ),
    "scaled_update": lambda **kw: token.update_scaled_ui_amount_multiplier(
        A, B, 1.25, -7, **kw
    ),
    "permissioned_burn": lambda **kw: token.permissioned_burn(A, B, C, D, 1000, **kw),
    "permissioned_burn_checked": lambda **kw: token.permissioned_burn_checked(
        A, B, C, D, 1000, 6, **kw
    ),
    "recover_nested_cross": lambda **kw: token.recover_nested_with_token_programs(
        A, B, C, TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, **kw
    ),
    "recover_nested_same": lambda **kw: token.recover_nested_with_token_programs(
        A, B, C, TOKEN_2022_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, **kw
    ),
}
BUILDERS = {
    **WITH_MULTISIG,
    **{
        f"{name}_ms": lambda build=build: build(**SIGNERS)
        for name, build in WITH_MULTISIG.items()
    },
    "unwrap_lamports_all": lambda: token.unwrap_lamports(A, B, C, **T22),
    "create_native_mint": lambda: token.create_native_mint(A),
    "amount_to_ui": lambda: token.amount_to_ui_amount_instruction(A, 1000, **T22),
    "ui_to_amount": lambda: token.ui_amount_to_amount_instruction(A, "1.25", **T22),
    "get_account_data_size": lambda: token.get_account_data_size_instruction(
        A, [Ext.IMMUTABLE_OWNER]
    ),
    "immutable_owner_classic": lambda: token.initialize_immutable_owner(
        A, token_program_id=TOKEN_PROGRAM_ID
    ),
    "set_authority_burn": lambda: token.set_authority(
        A, B, token.AuthorityType.PERMISSIONED_BURN, C, **T22
    ),
    "group_pointer_init": lambda: token.initialize_group_pointer(A, B, None),
    "group_member_pointer_init": lambda: token.initialize_group_member_pointer(
        A, None, B
    ),
    "scaled_init": lambda: token.initialize_scaled_ui_amount(A, B, 0.5),
    "permissioned_burn_init": lambda: token.initialize_permissioned_burn(A, B),
    "group_init": lambda: token.initialize_token_group(B, C, D, 77, group=A),
    "group_max": lambda: token.update_token_group_max_size(A, B, 77),
    "group_auth": lambda: token.update_token_group_authority(A, B, C),
    "group_auth_none": lambda: token.update_token_group_authority(A, B, None),
    "member_init": lambda: token.initialize_token_group_member(B, C, D, E, member=A),
    "metadata_auth": lambda: token.update_token_metadata_authority(A, B, C),
    "metadata_auth_none": lambda: token.update_token_metadata_authority(A, B, None),
    "metadata_emit": lambda: token.emit_token_metadata(A, 3),
    "nonce_seed0": lambda: system.create_nonce_account_with_seed(
        A, B, C, "seed", D, 1000
    )[0],
    "nonce_seed1": lambda: system.create_nonce_account_with_seed(
        A, B, C, "seed", D, 1000
    )[1],
    "transfer_many0": lambda: system.transfer_many(A, [(B, 1), (C, 2)])[0],
    "transfer_many1": lambda: system.transfer_many(A, [(B, 1), (C, 2)])[1],
    "lockup": lambda: programs.set_stake_lockup(
        A, B, unix_timestamp=-5, new_custodian=C
    ),
    "lockup_all": lambda: programs.set_stake_lockup(A, B, epoch=9),
    "lockup_checked": lambda: programs.set_stake_lockup_checked(
        A, B, unix_timestamp=-5, new_custodian=C
    ),
    "lockup_checked_nocust": lambda: programs.set_stake_lockup_checked(A, B, epoch=9),
    "init_checked": lambda: programs.initialize_stake_checked(A, Authorized(B, C)),
    "auth_checked": lambda: programs.authorize_stake_checked(A, B, C, WITHDRAWER),
    "auth_checked_cust": lambda: programs.authorize_stake_checked(
        A, B, C, WITHDRAWER, D
    ),
    "auth_seed": lambda: programs.authorize_stake_with_seed(
        A, B, "sé", C, D, WITHDRAWER
    ),
    "auth_checked_seed": lambda: programs.authorize_stake_checked_with_seed(
        A, B, "sé", C, D, WITHDRAWER
    ),
    "auth_seed_cust": lambda: programs.authorize_stake_with_seed(
        A, B, "sé", C, D, WITHDRAWER, E
    ),
    "auth_checked_seed_cust": lambda: programs.authorize_stake_checked_with_seed(
        A, B, "sé", C, D, WITHDRAWER, E
    ),
    "min_delegation": programs.get_stake_minimum_delegation,
    "deactivate_delinquent": lambda: programs.deactivate_delinquent_stake(A, B, C),
    "move_stake": lambda: programs.move_stake(A, B, C, 1000),
    "move_lamports": lambda: programs.move_stake_lamports(A, B, C, 1000),
}


def test_every_vector_has_a_builder() -> None:
    assert BUILDERS.keys() == VECTORS.keys()


@pytest.mark.parametrize("name", VECTORS)
def test_instruction_matches_rust_interface(name: str) -> None:
    program, metas, data = VECTORS[name]
    instruction = BUILDERS[name]()
    expected = []
    for meta in metas.split():
        key, _, flags = meta.partition("+")
        if key.isdigit():
            public_key = pk(int(key))
        else:
            public_key = NAMED_KEYS.get(key) or PublicKey(key)
        expected.append((public_key, "s" in flags, "w" in flags))
    keys = {str(n): bytes(pk(n)).hex() for n in range(1, 8)} | {"0": "00" * 32}

    assert instruction.program_id == NAMED_KEYS[program]
    assert [
        (meta.public_key, meta.is_signer, meta.is_writable) for meta in instruction.keys
    ] == expected
    assert instruction.data.hex() == re.sub(
        r"\{(\d)\}", lambda match: keys[match[1]], data
    )


NONE = bytes(32)
DECODED = {
    Ext.TRANSFER_FEE_AMOUNT: (struct.pack("<Q", 7), token.TransferFeeAmount(7)),
    Ext.MINT_CLOSE_AUTHORITY: (bytes(A), token.MintCloseAuthority(A)),
    Ext.PERMANENT_DELEGATE: (NONE, token.PermanentDelegate(None)),
    Ext.DEFAULT_ACCOUNT_STATE: (
        b"\2",
        token.DefaultAccountState(token.TokenAccountState.FROZEN),
    ),
    Ext.IMMUTABLE_OWNER: (b"", token.ExtensionMarker(Ext.IMMUTABLE_OWNER)),
    Ext.NON_TRANSFERABLE: (b"", token.ExtensionMarker(Ext.NON_TRANSFERABLE)),
    Ext.NON_TRANSFERABLE_ACCOUNT: (
        b"",
        token.ExtensionMarker(Ext.NON_TRANSFERABLE_ACCOUNT),
    ),
    Ext.PAUSABLE_ACCOUNT: (b"", token.ExtensionMarker(Ext.PAUSABLE_ACCOUNT)),
    Ext.MEMO_TRANSFER: (b"\1", token.MemoTransfer(True)),
    Ext.CPI_GUARD: (b"\0", token.CpiGuard(False)),
    Ext.INTEREST_BEARING_CONFIG: (
        bytes(A) + struct.pack("<qhqh", -1, -2, 3, 4),
        InterestBearingConfig(A, -1, -2, 3, 4),
    ),
    Ext.TRANSFER_HOOK: (bytes(A) + NONE, token.TransferHook(A, None)),
    Ext.TRANSFER_HOOK_ACCOUNT: (b"\1", token.TransferHookAccount(True)),
    Ext.PAUSABLE: (bytes(A) + b"\1", token.PausableConfig(A, True)),
    Ext.GROUP_POINTER: (NONE + bytes(B), token.GroupPointer(None, B)),
    Ext.GROUP_MEMBER_POINTER: (
        bytes(A) + bytes(B),
        token.GroupMemberPointer(A, B),
    ),
    Ext.TOKEN_GROUP: (
        NONE + bytes(B) + struct.pack("<QQ", 1, 9),
        token.TokenGroup(None, B, 1, 9),
    ),
    Ext.TOKEN_GROUP_MEMBER: (
        bytes(A) + bytes(B) + struct.pack("<Q", 3),
        token.TokenGroupMember(A, B, 3),
    ),
    Ext.SCALED_UI_AMOUNT: (
        bytes(A) + struct.pack("<dqd", 1.5, -4, 2.5),
        ScaledUiAmountConfig(A, 1.5, -4, 2.5),
    ),
    Ext.PERMISSIONED_BURN: (bytes(A), token.PermissionedBurnConfig(A)),
    Ext.CONFIDENTIAL_TRANSFER_MINT: (
        bytes(A) + b"\1" + NONE,
        token.ConfidentialTransferMint(A, True, None),
    ),
    Ext.CONFIDENTIAL_TRANSFER_FEE_CONFIG: (
        bytes(A) + bytes(B) + b"\1" + bytes(64),
        token.ConfidentialTransferFeeConfig(A, bytes(B), True, bytes(64)),
    ),
}


@pytest.mark.parametrize("extension_type", DECODED, ids=lambda item: item.name)
def test_extension_decoder(extension_type: Ext) -> None:
    raw, expected = DECODED[extension_type]
    assert parse_extension(TLVExtension(extension_type, raw)) == expected
    for bad in (raw + b"\0", raw[:-1] if raw else b"\0\0"):
        with pytest.raises(ValueError):
            parse_extension(TLVExtension(extension_type, bad))


def _state(cls, extensions):
    if cls is token.TokenMint:
        base = (None, 0, 6, True, None)
    else:
        state = token.TokenAccountState.INITIALIZED
        base = (A, B, 0, None, state, None, 0, None)
    return cls(*base, TOKEN_2022_PROGRAM_ID, extensions)


def test_typed_extension_properties() -> None:
    fees = bytes(A) + bytes(B) + struct.pack("<QQQHQQH", 1, 2, 3, 4, 5, 6, 7)
    pointer = bytes(A) + bytes(B)
    payloads = {kind: raw for kind, (raw, _) in DECODED.items() if raw} | {
        Ext.TRANSFER_FEE_CONFIG: fees,
        Ext.METADATA_POINTER: pointer,
        Ext.TOKEN_METADATA: pointer + struct.pack("<III", 0, 0, 0) + bytes(4),
    }
    checked = 0
    for cls in (token.TokenMint, token.TokenAccount):
        names = [
            name
            for name, item in vars(cls).items()
            if isinstance(item, property) and not name.startswith("is_")
        ]
        entries = tuple(TLVExtension(kind, raw) for kind, raw in payloads.items())
        full, empty = _state(cls, entries), _state(cls, ())
        by_class = {type(parse_extension(entry)): entry for entry in entries}
        for name in names:
            value = getattr(full, name)
            assert value == parse_extension(by_class[type(value)])
            assert getattr(empty, name) is None
        checked += len(names)
    assert checked == len(payloads)

    config = _state(token.TokenMint, (TLVExtension(1, fees),)).transfer_fee_config
    assert config == TransferFeeConfig(
        A, B, 1, TransferFee(2, 3, 4), TransferFee(5, 6, 7)
    )
    with pytest.raises(ValueError):
        _ = _state(token.TokenMint, (TLVExtension(1, b""),)).transfer_fee_config


@pytest.mark.parametrize(
    "name",
    """transfer_fee_config mint_close_authority default_account_state
    non_transferable_mint permanent_delegate interest_bearing_mint transfer_hook
    metadata_pointer pausable_config group_pointer group_member_pointer
    scaled_ui_amount permissioned_burn""".split(),
)
def test_pre_mint_initializers_document_order_and_size(name: str) -> None:
    doc = getattr(token, f"initialize_{name}").__doc__
    assert "before ``initialize_mint2``" in doc
    extension = re.search(r"get_mint_len\(\[TokenExtensionType\.(\w+)", doc)[1]
    assert get_mint_len([Ext[extension]]) > 165


def test_extension_decoders_reject_wrong_type_and_values() -> None:
    with pytest.raises(ValueError):
        token.parse_cpi_guard(TLVExtension(Ext.MEMO_TRANSFER, b"\1"))
    with pytest.raises(ValueError):
        token.parse_cpi_guard(b"\2")
    with pytest.raises(ValueError):
        token.parse_default_account_state(b"\3")
    for type_id in (Ext.CONFIDENTIAL_TRANSFER_ACCOUNT, 999):
        with pytest.raises(token.UnsupportedTokenExtensionError):
            parse_extension(TLVExtension(type_id, b""))


@pytest.mark.parametrize("value", [0.0, -1.0, 5e-324, float("inf"), float("nan")])
def test_scaled_multiplier_must_be_positive_and_normal(value: float) -> None:
    with pytest.raises(ValueError):
        token.initialize_scaled_ui_amount(A, B, value)


def test_transfer_fee_epoch_selection_and_inverse() -> None:
    older, newer = TransferFee(5, 5_000, 100), TransferFee(7, 10, 10_000)
    config = TransferFeeConfig(None, None, 0, older, newer)
    assert config.get_epoch_fee(6) is older
    assert config.get_epoch_fee(7) is newer
    assert config.calculate_epoch_fee(6, 10_001) == 101
    assert config.calculate_epoch_fee(7, 10_001) == 10
    assert config.calculate_inverse_epoch_fee(6, 9_900) == 100
    assert older.calculate_pre_fee_amount(9_900) == 10_000
    assert older.calculate_post_fee_amount(10_000) == 9_900
    assert older.calculate_pre_fee_amount(10**9) == 10**9 + 5_000
    assert newer.calculate_pre_fee_amount(1) == 11
    assert newer.calculate_pre_fee_amount(0) == 0
    with pytest.raises(ValueError):
        newer.calculate_pre_fee_amount((1 << 64) - 1)


def scaled(multiplier: float) -> ScaledUiAmountConfig:
    return ScaledUiAmountConfig(None, multiplier, 9, multiplier)


# Produced by ``ScaledUiAmountConfig`` in the Rust interface crate.
@pytest.mark.parametrize(
    ("amount", "decimals", "multiplier", "text", "ui_amount", "expected"),
    [
        (5, 1, 0.5, "5.", "0.2", 100),
        (25, 1, 0.1, "+7", "0.2", 700),
        (1000, 23, 1.0, "nan", "0.00000000000000000001", None),
        (3, 30, 1.5, "1_0", "0.000000000000000000000000000004", None),
        (15, 1, 1.0, " 1", "1.5", None),
        (2**64 - 1, 0, 1.0, str(2**64), str(2**64), 2**64 - 1),
        (2**64 - 1, 0, 1e300, "1e3", "inf", 0),
        (0, 3, 1.0, "-1", "0", None),
        (1, 2, 1.0, "", "0.01", None),
    ],
)
def test_scaled_ui_amount_matches_rust(
    amount, decimals, multiplier, text, ui_amount, expected
) -> None:
    config = scaled(multiplier)
    assert config.amount_to_ui_amount(amount, decimals, 0) == ui_amount
    if expected is None:
        with pytest.raises(ValueError):
            config.ui_amount_to_amount(text, decimals, 0)
    else:
        assert config.ui_amount_to_amount(text, decimals, 0) == expected


def test_scaled_multiplier_switches_at_its_timestamp() -> None:
    config = ScaledUiAmountConfig(None, 2.0, 100, 3.0)
    assert config.amount_to_ui_amount(10, 1, 99) == "2"
    assert config.amount_to_ui_amount(10, 1, 100) == "3"


def test_interest_ui_amount_matches_rust() -> None:
    config = InterestBearingConfig(None, 0, 0, 0, 32767)
    assert config.amount_to_ui_amount(15, 1, 0) == "1.5"
    assert config.ui_amount_to_amount("0.25", 1, 0) == 3
    assert config.amount_to_ui_amount(1000, 2, 31556736 * 1000) == "inf"
    # 5% continuously compounded for one 365.24-day year.
    year = InterestBearingConfig(None, 0, 500, 0, 500)
    assert year.amount_to_ui_amount(10**18, 18, 31556736)[:12] == "1.0512710963"


def test_borsh_collections_match_borsh_rs() -> None:
    entries = {"b": 1, "é": 2, "a": 3, "ab": 4}
    data = bytes.fromhex("040000000100000061030200000061620401000000620102000000c3a902")
    writer = BorshWriter().write_map(
        entries, BorshWriter.write_string, BorshWriter.write_u8
    )
    assert writer.to_bytes() == data
    reader = BorshReader(data)
    assert reader.read_map(BorshReader.read_string, BorshReader.read_u8) == entries

    data = bytes.fromhex("03000000ffff02002c01")
    assert bytes(BorshWriter().write_set({2, 300, -1}, BorshWriter.write_i16)) == data
    assert BorshReader(data).read_set(BorshReader.read_i16) == {-1, 2, 300}

    writer = BorshWriter().write_enum(0).write_enum(1, 258, BorshWriter.write_u16)
    writer.write_enum(2, (7, True), lambda w, v: w.write_u8(v[0]).write_bool(v[1]))
    assert writer.to_bytes().hex() == "00010201020701"
    reader = BorshReader(writer.to_bytes())
    variants = [None, BorshReader.read_u16, lambda r: (r.read_u8(), r.read_bool())]
    decoded = [reader.read_enum(variants) for _ in range(3)]
    assert decoded == [(0, None), (1, 258), (2, (7, True))]

    writer = BorshWriter().write_array([1, 2, 3], BorshWriter.write_u16)
    assert writer.to_bytes().hex() == "010002000300"
    reader = BorshReader(writer.to_bytes())
    assert reader.read_array(3, BorshReader.read_u16) == [1, 2, 3]


def test_borsh_sets_of_public_keys_sort_by_bytes() -> None:
    low, high = PublicKey(b"\1" + bytes(31)), PublicKey(b"\2" + bytes(31))
    data = BorshWriter().write_set({high, low}, BorshWriter.write_pubkey).to_bytes()
    assert data[4] == 1
    assert BorshReader(data).read_set(BorshReader.read_pubkey) == {low, high}


@pytest.mark.parametrize("payload", ["020000000201", "020000000101", "ffffffff"])
def test_borsh_sets_reject_unsorted_repeated_and_truncated(payload: str) -> None:
    with pytest.raises(ValueError):
        BorshReader(bytes.fromhex(payload)).read_set(BorshReader.read_u8)
    with pytest.raises(ValueError):
        BorshReader(bytes.fromhex(payload)).read_map(
            BorshReader.read_u8, lambda reader: None
        )


def test_borsh_rejects_unknown_variant_and_negative_length() -> None:
    with pytest.raises(ValueError):
        BorshReader(b"\2").read_enum([None, None])
    with pytest.raises(ValueError):
        BorshReader(b"").read_array(-1, BorshReader.read_u8)


def test_borsh_256_bit_integers() -> None:
    for value in (0, 1 << 200, (1 << 256) - 1):
        data = BorshWriter().write_u256(value).to_bytes()
        assert data == value.to_bytes(32, "little")
        assert BorshReader(data).read_u256() == value
    for value in (-(1 << 255), -1, (1 << 255) - 1):
        data = BorshWriter().write_i256(value).to_bytes()
        assert len(data) == 32 and BorshReader(data).read_i256() == value
    for write, value in (
        (BorshWriter.write_u256, 1 << 256),
        (BorshWriter.write_u256, -1),
        (BorshWriter.write_i256, 1 << 255),
    ):
        with pytest.raises(ValueError):
            write(BorshWriter(), value)


# ``bincode::serialize`` of a ``StakeStateV2::Stake`` in Rust, before zero padding.
STAKE_STATE = bytes.fromhex(
    "0200000080d52200000000000102030405060708090a0b0c0d0e0f101112131415161718"
    "191a1b1c1d1e1f2002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d"
    "1e1f2021fbffffffffffffff0900000000000000030405060708090a0b0c0d0e0f101112"
    "131415161718191a1b1c1d1e1f2021220405060708090a0b0c0d0e0f1011121314151617"
    "18191a1b1c1d1e1f20212223e8030000000000000300000000000000ffffffffffffffff"
    "000000000000d03f2a0000000000000000"
)


def test_stake_state_decoder() -> None:
    state = parse_stake_state(STAKE_STATE.ljust(STAKE_ACCOUNT_LENGTH, b"\0"))
    assert state.state is StakeStateType.STAKE
    assert state.meta == programs.StakeMeta(
        2282880, Authorized(A, B), programs.Lockup(-5, 9, C)
    )
    assert state.delegation == programs.StakeDelegation(D, 1000, 3, None)
    assert (state.credits_observed, state.flags) == (42, 0)

    empty = parse_stake_state(bytes(STAKE_ACCOUNT_LENGTH))
    assert empty == programs.StakeState(StakeStateType.UNINITIALIZED)
    for bad in (b"", STAKE_STATE[:-1], b"\4" + bytes(199), bytes(201)):
        with pytest.raises(ValueError):
            parse_stake_state(bad)


def test_split_and_checked_stake_creation() -> None:
    create, split = programs.create_split_stake_account(A, B, C, D, 1000, 77)
    assert create == system.create_account(A, D, 77, 200, STAKE_PROGRAM_ID)
    assert split == programs.split_stake(B, C, D, 1000)
    create, init = programs.create_stake_account_checked(A, B, Authorized(C, D), 5)
    assert create == system.create_account(A, B, 5, 200, STAKE_PROGRAM_ID)
    assert init == programs.initialize_stake_checked(B, Authorized(C, D))
    with pytest.raises(ValueError):
        programs.authorize_stake_with_seed(A, B, "é" * 17, C, D, WITHDRAWER)


live = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("SOLATHON_RUN_LIVE_TESTS") != "1"
        or shutil.which("solana-test-validator") is None,
        reason="Set SOLATHON_RUN_LIVE_TESTS=1 with solana-test-validator installed",
    ),
]
RPC_URL = "http://127.0.0.1:28899"


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    # A running local validator can be reused, for example one with cloned programs.
    url = os.environ.get("SOLATHON_LIVE_RPC_URL")
    process = None
    if url is None:
        url = RPC_URL
        ledger = tmp_path_factory.mktemp("ledger")
        process = subprocess.Popen(
            ["solana-test-validator", "--reset", "--quiet", "--ledger", str(ledger)]
            + ["--rpc-port", "28899", "--faucet-port", "29900"]
            + ["--gossip-port", "28000", "--dynamic-port-range", "28001-28030"]
            + ["--slots-per-epoch", "32"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    payer = Keypair()
    try:
        with Client(url, local=True, timeout=5.0) as client:
            deadline = time.monotonic() + 60
            while not client.is_connected():
                if (process and process.poll() is not None) or (
                    time.monotonic() > deadline
                ):
                    raise RuntimeError("solana-test-validator did not start")
                time.sleep(0.3)
            airdrop = client.request_airdrop(payer.public_key, 100 * 10**9)
            client.confirm_transaction(airdrop, commitment="confirmed", timeout=30.0)

            def transaction(instructions, signers):
                return Transaction(
                    fee_payer=payer.public_key,
                    signers=[payer, *signers],
                    instructions=instructions,
                )

            def send(instructions: list[Instruction], *signers: Keypair) -> str:
                for attempt in range(20):
                    try:
                        return client.send_and_confirm_transaction(
                            transaction(instructions, signers),
                            commitment="confirmed",
                            options={"preflightCommitment": "confirmed"},
                            poll_interval=0.2,
                        )
                    except RPCRequestError as error:
                        # Stake error 16: epoch rewards are being paid. It ends soon.
                        detail = f"{error} {getattr(error, 'data', '')}"
                        if "'Custom': 16}" not in detail or attempt == 19:
                            raise
                        time.sleep(0.5)
                raise AssertionError("unreachable")

            def returned(instruction: Instruction) -> bytes:
                result = client.simulate_transaction(
                    transaction([instruction], ()), commitment="confirmed"
                )
                value = result.get("value", result)
                assert value["err"] is None, value
                return base64.b64decode(value["returnData"]["data"][0])

            def data(address: PublicKey) -> bytes:
                info = client.get_account_info(address, commitment="confirmed")
                return base64.b64decode(info.data[0])

            yield SimpleNamespace(
                client=client,
                payer=payer,
                send=send,
                returned=returned,
                data=data,
                url=url,
            )
    finally:
        if process:
            process.terminate()
            process.wait(timeout=15)


def _new_mint(chain, types, setup, *, extra_lamports: int = 0) -> PublicKey:
    mint, payer = Keypair(), chain.payer.public_key
    space = get_mint_len(types)
    rent = chain.client.get_minimum_balance_for_rent_exemption(space)
    chain.send(
        [
            system.create_account(
                payer,
                mint.public_key,
                rent + extra_lamports,
                space,
                TOKEN_2022_PROGRAM_ID,
            ),
            *setup(mint.public_key),
            token.initialize_mint2(mint.public_key, 6, payer, payer, **T22),
        ],
        mint,
    )
    return mint.public_key


def _extension(chain, address: PublicKey, extension_type: Ext):
    raw = chain.data(address)
    parse = token.parse_mint if raw[165:166] != b"\2" else token.parse_token_account
    return parse_extension(
        parse(raw, TOKEN_2022_PROGRAM_ID).get_extension(extension_type)
    )


def _skip_if_unsupported(error: RPCRequestError) -> None:
    text = str(error).lower()
    if "invalid instruction" in text or "0xc" in text:
        pytest.skip("this validator's bundled program predates the instruction")
    raise error


class TestLive:
    pytestmark = live

    def test_groups_pointers_and_metadata(self, chain) -> None:
        payer, other = chain.payer.public_key, Keypair()
        group = _new_mint(
            chain,
            [Ext.GROUP_POINTER, Ext.METADATA_POINTER, Ext.TRANSFER_HOOK],
            lambda mint: [
                token.initialize_group_pointer(mint, payer, None),
                token.initialize_metadata_pointer(mint, payer, None),
                token.initialize_transfer_hook(mint, payer, None),
            ],
            extra_lamports=10**8,
        )
        member = _new_mint(
            chain,
            [Ext.GROUP_MEMBER_POINTER],
            lambda mint: [token.initialize_group_member_pointer(mint, payer, None)],
            extra_lamports=10**8,
        )
        chain.send(
            [
                token.update_group_pointer(group, payer, group),
                token.update_metadata_pointer(group, payer, group),
                token.update_transfer_hook(group, payer, A),
                token.update_group_member_pointer(member, payer, member),
                token.initialize_token_group(group, payer, payer, 1),
                token.update_token_group_max_size(group, payer, 5),
                token.initialize_token_group_member(member, payer, group, payer),
                token.update_token_group_authority(group, payer, other.public_key),
            ]
        )
        assert _extension(chain, group, Ext.GROUP_POINTER) == token.GroupPointer(
            payer, group
        )
        assert _extension(chain, group, Ext.TRANSFER_HOOK) == token.TransferHook(
            payer, A
        )
        assert _extension(chain, group, Ext.TOKEN_GROUP) == token.TokenGroup(
            other.public_key, group, 1, 5
        )
        assert _extension(
            chain, member, Ext.GROUP_MEMBER_POINTER
        ) == token.GroupMemberPointer(payer, member)
        assert _extension(
            chain, member, Ext.TOKEN_GROUP_MEMBER
        ) == token.TokenGroupMember(member, group, 1)

        chain.send(
            [
                token.initialize_token_metadata(group, payer, payer, "Tök", "T", "u"),
                token.update_token_metadata_authority(group, payer, None),
            ]
        )
        metadata = _extension(chain, group, Ext.TOKEN_METADATA)
        assert metadata.name == "Tök" and metadata.update_authority is None
        emitted = chain.returned(token.emit_token_metadata(group))
        assert token.parse_token_metadata(emitted) == metadata
        assert (
            chain.returned(token.emit_token_metadata(group, 32, 40)) == emitted[32:40]
        )

    def test_ui_amounts_match_the_program(self, chain) -> None:
        payer = chain.payer.public_key
        amount = 123_456_789_012
        mint = _new_mint(
            chain,
            [Ext.SCALED_UI_AMOUNT],
            lambda mint: [token.initialize_scaled_ui_amount(mint, payer, 1.1)],
        )
        for multiplier in (None, 0.333):
            if multiplier:
                chain.send(
                    [token.update_scaled_ui_amount_multiplier(mint, payer, multiplier)]
                )
            config = _extension(chain, mint, Ext.SCALED_UI_AMOUNT)
            now = int(time.time())
            ui = config.amount_to_ui_amount(amount, 6, now)
            query = token.amount_to_ui_amount_instruction(mint, amount, **T22)
            assert chain.returned(query).decode() == ui
            query = token.ui_amount_to_amount_instruction(mint, ui, **T22)
            units = int.from_bytes(chain.returned(query), "little")
            assert units == config.ui_amount_to_amount(ui, 6, now)

        mint = _new_mint(
            chain,
            [Ext.INTEREST_BEARING_CONFIG],
            lambda mint: [token.initialize_interest_bearing_mint(mint, payer, 30_000)],
        )
        chain.send([token.update_interest_bearing_mint_rate(mint, payer, -20_000)])
        config = _extension(chain, mint, Ext.INTEREST_BEARING_CONFIG)
        assert (config.pre_update_average_rate, config.current_rate) == (
            30_000,
            -20_000,
        )
        query = token.amount_to_ui_amount_instruction(mint, amount, **T22)
        start = config.last_update_timestamp
        accepted = {
            config.amount_to_ui_amount(amount, 6, start + n) for n in range(120)
        }
        assert chain.returned(query).decode() in accepted

    def test_fees_reallocation_and_lamports(self, chain) -> None:
        payer = chain.payer.public_key
        mint = _new_mint(
            chain,
            [Ext.TRANSFER_FEE_CONFIG],
            lambda mint: [
                token.initialize_transfer_fee_config(mint, payer, payer, 100, 5_000)
            ],
            extra_lamports=10**7,
        )
        account = get_associated_token_address(payer, mint, TOKEN_2022_PROGRAM_ID)
        owner = Keypair().public_key
        target = get_associated_token_address(owner, mint, TOKEN_2022_PROGRAM_ID)
        size = chain.returned(
            token.get_account_data_size_instruction(mint, [Ext.IMMUTABLE_OWNER])
        )
        chain.send(
            [
                token.create_associated_token_account(payer, payer, mint, **T22),
                token.create_associated_token_account(payer, owner, mint, **T22),
                token.mint_to_checked(mint, account, payer, 1_000_000, 6, **T22),
                token.set_transfer_fee(mint, payer, 250, 9),
            ]
        )
        assert int.from_bytes(size, "little") == len(chain.data(account))
        config = _extension(chain, mint, Ext.TRANSFER_FEE_CONFIG)
        fees = (config.older_transfer_fee, config.newer_transfer_fee)
        assert [fee.transfer_fee_basis_points for fee in fees] == [100, 250]
        assert fees[1].epoch >= 2 and fees[1].maximum_fee == 9

        gross = fees[0].calculate_pre_fee_amount(9_900)
        fee = fees[0].calculate_fee(gross)
        chain.send(
            [
                token.transfer_checked_with_fee(
                    account, mint, target, payer, gross, 6, fee
                ),
                token.reallocate(account, payer, payer, [Ext.MEMO_TRANSFER]),
                token.enable_required_memo_transfers(account, payer),
                token.withdraw_excess_lamports(mint, owner, payer),
            ]
        )
        state = token.parse_token_account(chain.data(target), TOKEN_2022_PROGRAM_ID)
        assert (gross, fee, state.amount) == (10_000, 100, 9_900)
        assert _extension(
            chain, target, Ext.TRANSFER_FEE_AMOUNT
        ) == token.TransferFeeAmount(100)
        assert _extension(chain, account, Ext.MEMO_TRANSFER) == token.MemoTransfer(True)
        assert chain.client.get_balance(owner, commitment="confirmed") == 10**7

    def test_native_mint_and_classic_immutable_owner(self, chain) -> None:
        payer = chain.payer.public_key
        try:
            chain.data(NATIVE_MINT_2022)
        except (AttributeError, RPCRequestError):
            chain.send([token.create_native_mint(payer)])
        native = token.parse_mint(chain.data(NATIVE_MINT_2022), TOKEN_2022_PROGRAM_ID)
        assert native.decimals == 9

        account = Keypair()
        rent = chain.client.get_minimum_balance_for_rent_exemption(165)
        chain.send(
            [
                system.create_account(
                    payer, account.public_key, rent, 165, TOKEN_PROGRAM_ID
                ),
                token.initialize_immutable_owner(
                    account.public_key, token_program_id=TOKEN_PROGRAM_ID
                ),
            ],
            account,
        )

    def test_permissioned_burn(self, chain) -> None:
        payer, guard = chain.payer.public_key, Keypair()
        try:
            mint = _new_mint(
                chain,
                [Ext.PERMISSIONED_BURN],
                lambda mint: [
                    token.initialize_permissioned_burn(mint, guard.public_key)
                ],
            )
        except RPCRequestError as error:
            _skip_if_unsupported(error)
        account = get_associated_token_address(payer, mint, TOKEN_2022_PROGRAM_ID)
        args = (account, mint, guard.public_key, payer)
        chain.send(
            [
                token.create_associated_token_account(payer, payer, mint, **T22),
                token.mint_to_checked(mint, account, payer, 100, 6, **T22),
                token.permissioned_burn(*args, 10),
                token.permissioned_burn_checked(*args, 20, 6),
            ],
            guard,
        )
        state = token.parse_token_account(chain.data(account), TOKEN_2022_PROGRAM_ID)
        assert state.amount == 70
        assert _extension(
            chain, mint, Ext.PERMISSIONED_BURN
        ) == token.PermissionedBurnConfig(guard.public_key)
        with pytest.raises(RPCRequestError):
            chain.send([token.burn_checked(account, mint, payer, 1, 6, **T22)])

    def test_unwrap_lamports(self, chain) -> None:
        payer, to = chain.payer.public_key, Keypair().public_key
        mint = token.NATIVE_MINT
        account = get_associated_token_address(payer, mint)
        chain.send(
            [
                token.create_associated_token_account(payer, payer, mint),
                system.transfer(payer, account, 10**7),
                token.sync_native(account),
            ]
        )
        try:
            chain.send([token.unwrap_lamports(account, to, payer, 4 * 10**6)])
        except RPCRequestError as error:
            _skip_if_unsupported(error)
        chain.send([token.unwrap_lamports(account, to, payer)])
        assert chain.client.get_balance(to, commitment="confirmed") == 10**7

    def test_recover_nested(self, chain) -> None:
        payer = chain.payer.public_key
        owner_mint = _new_mint(chain, [], lambda mint: [])
        nested_mint = _new_mint(chain, [], lambda mint: [])
        outer = get_associated_token_address(payer, owner_mint, TOKEN_2022_PROGRAM_ID)
        nested = get_associated_token_address(outer, nested_mint, TOKEN_2022_PROGRAM_ID)
        chain.send(
            [
                token.create_associated_token_account(payer, payer, owner_mint, **T22),
                token.create_associated_token_account(payer, outer, nested_mint, **T22),
                token.create_associated_token_account(payer, payer, nested_mint, **T22),
                token.mint_to_checked(nested_mint, nested, payer, 5, 6, **T22),
                token.recover_nested_with_token_programs(
                    payer,
                    owner_mint,
                    nested_mint,
                    TOKEN_2022_PROGRAM_ID,
                    TOKEN_2022_PROGRAM_ID,
                ),
            ]
        )
        target = get_associated_token_address(payer, nested_mint, TOKEN_2022_PROGRAM_ID)
        state = token.parse_token_account(chain.data(target), TOKEN_2022_PROGRAM_ID)
        assert state.amount == 5

    def test_recover_nested_across_token_programs(self, chain) -> None:
        payer, owner_mint = chain.payer.public_key, Keypair()
        nested_mint = _new_mint(chain, [], lambda mint: [])
        rent = chain.client.get_minimum_balance_for_rent_exemption(82)
        outer = get_associated_token_address(payer, owner_mint.public_key)
        nested = get_associated_token_address(outer, nested_mint, TOKEN_2022_PROGRAM_ID)
        chain.send(
            [
                system.create_account(
                    payer, owner_mint.public_key, rent, 82, TOKEN_PROGRAM_ID
                ),
                token.initialize_mint2(owner_mint.public_key, 6, payer),
                token.create_associated_token_account(
                    payer, payer, owner_mint.public_key
                ),
                token.create_associated_token_account(payer, outer, nested_mint, **T22),
                token.create_associated_token_account(payer, payer, nested_mint, **T22),
                token.mint_to_checked(nested_mint, nested, payer, 5, 6, **T22),
            ],
            owner_mint,
        )
        recover = token.recover_nested_with_token_programs(
            payer,
            owner_mint.public_key,
            nested_mint,
            TOKEN_PROGRAM_ID,
            TOKEN_2022_PROGRAM_ID,
        )
        try:
            chain.send([recover])
        except RPCRequestError as error:
            if "do not result in a valid address" in str(error):
                pytest.skip("this validator's ATA program predates cross-program use")
            raise
        target = get_associated_token_address(payer, nested_mint, TOKEN_2022_PROGRAM_ID)
        state = token.parse_token_account(chain.data(target), TOKEN_2022_PROGRAM_ID)
        assert state.amount == 5

    def test_system_helpers(self, chain) -> None:
        payer, to = chain.payer.public_key, Keypair().public_key
        nonce = PublicKey.create_with_seed(payer, "nonce-1", SYSTEM_PROGRAM_ID)
        chain.send(
            [
                *system.transfer_many(payer, [(to, 10**6), (to, 2 * 10**6)]),
                *system.create_nonce_account_with_seed(
                    payer, nonce, payer, "nonce-1", to, 1_447_680
                ),
            ]
        )
        assert chain.client.get_balance(to, commitment="confirmed") == 3 * 10**6
        state = system.NonceAccount.from_account_data(chain.data(nonce))
        assert state.authorized_pubkey == to

    def test_stake_authorities_and_lockup(self, chain) -> None:
        payer = chain.payer.public_key
        stake, second, staker, custodian = (Keypair() for _ in range(4))
        seeded = PublicKey.create_with_seed(payer, "auth", SYSTEM_PROGRAM_ID)
        both = Authorized(payer, payer)
        address = stake.public_key
        chain.send(
            [
                *programs.create_stake_account_checked(payer, address, both, 10**10),
                programs.authorize_stake_checked(
                    address, payer, staker.public_key, StakeAuthorize.STAKER
                ),
                programs.authorize_stake(
                    address, staker.public_key, seeded, StakeAuthorize.STAKER
                ),
                programs.authorize_stake_with_seed(
                    address,
                    payer,
                    "auth",
                    SYSTEM_PROGRAM_ID,
                    seeded,
                    StakeAuthorize.STAKER,
                ),
                programs.authorize_stake_checked_with_seed(
                    address,
                    payer,
                    "auth",
                    SYSTEM_PROGRAM_ID,
                    staker.public_key,
                    StakeAuthorize.STAKER,
                ),
            ],
            stake,
            staker,
        )
        chain.send(
            [
                programs.set_stake_lockup(
                    address, payer, epoch=10**6, new_custodian=payer
                ),
                programs.set_stake_lockup_checked(
                    address,
                    payer,
                    unix_timestamp=4 * 10**9,
                    new_custodian=custodian.public_key,
                ),
            ],
            custodian,
        )
        state = parse_stake_state(chain.data(address))
        assert state.state is StakeStateType.INITIALIZED
        assert state.meta.authorized == Authorized(staker.public_key, payer)
        assert state.meta.lockup == programs.Lockup(
            4 * 10**9, 10**6, custodian.public_key
        )

        rent = chain.client.get_minimum_balance_for_rent_exemption(STAKE_ACCOUNT_LENGTH)
        chain.send(
            programs.create_split_stake_account(
                payer,
                address,
                staker.public_key,
                second.public_key,
                4 * 10**9,
                rent,
            ),
            staker,
            second,
        )
        assert parse_stake_state(chain.data(second.public_key)).meta == state.meta
        chain.send(
            [
                programs.move_stake_lamports(
                    second.public_key, address, staker.public_key, 10**9
                )
            ],
            staker,
        )
        balance = chain.client.get_balance(address, commitment="confirmed")
        assert balance == 7 * 10**9

    def test_active_stake(self, chain) -> None:
        client, payer = chain.client, chain.payer.public_key
        votes = client.get_vote_accounts()
        vote = PublicKey((votes["current"] + votes["delinquent"])[0]["votePubkey"])
        minimum = chain.returned(programs.get_stake_minimum_delegation())
        assert int.from_bytes(minimum, "little") >= 1

        stakes = [Keypair(), Keypair()]
        first, second = (stake.public_key for stake in stakes)
        for stake in stakes:
            address = stake.public_key
            chain.send(
                [
                    *programs.create_stake_account(
                        payer, address, Authorized(payer, payer), 5 * 10**9
                    ),
                    programs.delegate_stake(address, payer, vote),
                ],
                stake,
            )
        state = parse_stake_state(chain.data(first))
        shown = json.loads(
            subprocess.run(
                ["solana", "-u", chain.url, "stake-account", str(first)]
                + ["--output", "json", "--commitment", "confirmed"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout
        )
        assert shown["stakeType"] == "Stake"
        assert shown["delegatedStake"] == state.delegation.stake
        assert shown["delegatedVoteAccountAddress"] == str(
            state.delegation.voter_pubkey
        )
        assert shown["activationEpoch"] == state.delegation.activation_epoch
        assert shown["staker"] == str(state.meta.authorized.staker)
        assert shown["withdrawer"] == str(state.meta.authorized.withdrawer)
        assert shown["rentExemptReserve"] == state.meta.rent_exempt_reserve
        assert shown["creditsObserved"] == state.credits_observed
        assert state.delegation.deactivation_epoch is None

        started = parse_stake_state(chain.data(second)).delegation.activation_epoch
        deadline = time.monotonic() + 90
        while client.get_epoch_info(commitment="confirmed").epoch <= started:
            if time.monotonic() > deadline:
                pytest.skip("epochs on this validator are too long to activate stake")
            time.sleep(0.5)
        chain.send([programs.move_stake(first, second, payer, 10**9)])
        delegations = [
            parse_stake_state(chain.data(address)).delegation.stake
            for address in (first, second)
        ]
        assert delegations[1] - delegations[0] == 2 * 10**9
        chain.send([programs.deactivate_stake(first, payer)])
        delegation = parse_stake_state(chain.data(first)).delegation
        assert delegation.deactivation_epoch is not None

    def test_deactivate_delinquent_stake(self, chain, tmp_path) -> None:
        client, payer = chain.client, chain.payer.public_key
        healthy = PublicKey(client.get_vote_accounts()["current"][0]["votePubkey"])
        silent, stake = Keypair(), Keypair()
        paths = []
        for name, keypair in (
            ("payer", chain.payer),
            ("vote", silent),
            ("identity", Keypair()),
        ):
            path = tmp_path / f"{name}.json"
            path.write_text(json.dumps(list(bytes(keypair.private_key))))
            path.chmod(0o600)
            paths.append(str(path))
        subprocess.run(
            ["solana", "-u", chain.url, "-k", paths[0], "create-vote-account"]
            + [paths[1], paths[2], str(payer), "--commitment", "confirmed"]
            + ["--allow-unsafe-authorized-withdrawer"],
            capture_output=True,
            check=True,
        )
        address = stake.public_key
        chain.send(
            [
                *programs.create_stake_account(
                    payer, address, Authorized(payer, payer), 5 * 10**9
                ),
                programs.delegate_stake(address, payer, silent.public_key),
            ],
            stake,
        )
        # The reference account must have voted in each of the last five epochs.
        deadline = time.monotonic() + 150
        while client.get_epoch_info(commitment="confirmed").epoch < 6:
            if time.monotonic() > deadline:
                pytest.skip("epochs on this validator are too long")
            time.sleep(0.5)
        deactivate = programs.deactivate_delinquent_stake(
            address, silent.public_key, healthy
        )
        chain.send([deactivate])
        delegation = parse_stake_state(chain.data(address)).delegation
        assert delegation.deactivation_epoch is not None
