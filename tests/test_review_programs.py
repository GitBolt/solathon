"""Regression tests for instruction wire formats, decoders and Solana Pay.

``VECTORS`` holds the program id, account metas and data produced by the reference
implementations for the same inputs: solders/spl-token-py for the System, Compute
Budget and classic Token programs, and the compiled Rust interface crates for
Token-2022, token-metadata, associated-token-account, stake and lookup tables.

Metas are written ``<key>+<flags>`` where key ``N`` is ``bytes(range(N, N + 32))``
and the flags are ``s`` (signer) and ``w`` (writable).
"""

from __future__ import annotations

import base64
import os
import shutil
import struct
import subprocess
import time
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from solathon import Client, Keypair, PublicKey, Transaction, programs, token
from solathon.borsh import BorshReader, BorshWriter
from solathon.core import compute_budget
from solathon.core import instructions as system
from solathon.core.instructions import AccountMeta, Instruction, NonceAccount
from solathon.core.layouts import (
    SYSTEM_PROGRAM_ID,
    SYSVAR_CLOCK_ID,
    SYSVAR_RECENT_BLOCKHASHES_ID,
    SYSVAR_RENT_ID,
    SYSVAR_STAKE_HISTORY_ID,
)
from solathon.solana_pay import fetch_transaction, validate_transfer
from solathon.token import (
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TLVExtension,
    TokenAccountState,
    get_account_len,
    get_associated_token_address,
    get_mint_len,
    parse_metadata_pointer,
    parse_mint,
    parse_tlv_extensions,
    parse_token_account,
    parse_token_metadata,
    parse_transfer_fee_config,
    token_amount_to_base_units,
)
from solathon.token import TokenExtensionType as Ext
from solathon.utils import RPCRequestError


def pk(start: int) -> PublicKey:
    return PublicKey(bytes(range(start, start + 32)))


NAMED_KEYS = {
    "blockhashes": SYSVAR_RECENT_BLOCKHASHES_ID,
    "clock": SYSVAR_CLOCK_ID,
    "history": SYSVAR_STAKE_HISTORY_ID,
    "rent": SYSVAR_RENT_ID,
    "system": SYSTEM_PROGRAM_ID,
}
A, B, C, D, E = (pk(index) for index in range(1, 6))
CLASSIC_MULTISIG = {"multisig_signers": [pk(6), pk(7)]}
T22 = {"token_program_id": TOKEN_2022_PROGRAM_ID}

# fmt: off
VECTORS = {
    "sys_transfer": ('11111111111111111111111111111111', '1+sw 2+w', '02000000e803000000000000'),
    "sys_create": ('11111111111111111111111111111111', '1+sw 2+sw', '00000000e803000000000000a500000000000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "sys_create_seed": ('11111111111111111111111111111111', '1+sw 2+w 3+s', '03000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122030000000000000073c3a9e80300000000000009000000000000000405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20212223'),
    "sys_assign": ('11111111111111111111111111111111', '1+sw', '0100000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "sys_assign_seed": ('11111111111111111111111111111111', '1+w 2+s', '0a00000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202102000000000000006162030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "sys_allocate": ('11111111111111111111111111111111', '1+sw', '080000004d00000000000000'),
    "sys_allocate_seed": ('11111111111111111111111111111111', '1+w 2+s', '0900000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021020000000000000061624d00000000000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "sys_transfer_seed": ('11111111111111111111111111111111', '1+w 2+s 4+w', '0b000000e80300000000000002000000000000006162030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "nonce_advance": ('11111111111111111111111111111111', '1+w blockhashes 2+s', '04000000'),
    "nonce_withdraw": ('11111111111111111111111111111111', '1+w 2+w blockhashes rent 3+s', '05000000e803000000000000'),
    "nonce_init": ('11111111111111111111111111111111', '1+w blockhashes rent', '0600000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "nonce_authorize": ('11111111111111111111111111111111', '1+w 2+s', '07000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "cb_heap": ('ComputeBudget111111111111111111111111111111', '', '0100000100'),
    "cb_limit": ('ComputeBudget111111111111111111111111111111', '', '0239300000'),
    "cb_price": ('ComputeBudget111111111111111111111111111111', '', '033930000000000000'),
    "tok_init_mint": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w rent', '000602030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202101030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "tok_init_account": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3 rent', '01'),
    "tok_init_multisig": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w rent 6 7', '0202'),
    "tok_transfer": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '03e803000000000000'),
    "tok_transfer_checked": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3+w 4 6+s 7+s', '0ce80300000000000009'),
    "tok_approve": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3 6+s 7+s', '04e803000000000000'),
    "tok_approve_checked": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3 4 6+s 7+s', '0de80300000000000009'),
    "tok_revoke": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 6+s 7+s', '05'),
    "tok_set_authority": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 6+s 7+s', '060201030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "tok_mint_to": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '07e803000000000000'),
    "tok_mint_to_checked": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '0ee80300000000000009'),
    "tok_burn": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '08e803000000000000'),
    "tok_burn_checked": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '0fe80300000000000009'),
    "tok_close": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2+w 3 6+s 7+s', '09'),
    "tok_freeze": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3 6+s 7+s', '0a'),
    "tok_thaw": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w 2 3 6+s 7+s', '0b'),
    "tok_sync": ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '1+w', '11'),
    "ata_create_idempotent": ('ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL', '1+sw DDbzy6sTvr9FYZjUMpKD2kyY81njgdMhaXY1Fn7fVVfM+w 2 3 system TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA', '01'),
    "initialize_mint2": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '140602030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202100'),
    "initialize_mint2_freeze": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '140602030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202101030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "initialize_account2": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 rent', '10030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "initialize_account3": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2', '12030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122'),
    "initialize_multisig2": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 6 7', '1302'),
    "set_authority_none": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '061000'),
    "mint_close_authority": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '190102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "mint_close_authority_none": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '1900'),
    "immutable_owner": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '16'),
    "non_transferable": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '20'),
    "permanent_delegate": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '2302030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "fee_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '1a000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202100fa000000000000010000'),
    "fee_transfer": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 3+w 4+s', '1a01e803000000000000061900000000000000'),
    "fee_withdraw_mint": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+w 3+s', '1a02'),
    "fee_withdraw_accounts": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1 2+w 3+s 4+w 5+w', '1a0302'),
    "default_state_update": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '1c0101'),
    "memo_on": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '1e00'),
    "memo_off": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '1e01'),
    "cpi_on": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '2200'),
    "cpi_off": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '2201'),
    "interest_update": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '2101d4fe'),
    "pause": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '2c01'),
    "resume": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', '2c02'),
    "fee_transfer_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 3+w 4 6+s 7+s', '1a01e803000000000000061900000000000000'),
    "fee_withdraw_mint_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+w 3 6+s 7+s', '1a02'),
    "fee_withdraw_accounts_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1 2+w 3 6+s 7+s 4+w 5+w', '1a0302'),
    "default_state_update_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '1c0101'),
    "memo_on_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '1e00'),
    "memo_off_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '1e01'),
    "cpi_on_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '2200'),
    "cpi_off_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '2201'),
    "interest_update_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '2101d4fe'),
    "pause_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '2c01'),
    "resume_ms": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 6+s 7+s', '2c02'),
    "fee_harvest": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+w 3+w', '1a04'),
    "default_state_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '1c0002'),
    "interest_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '210002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021d4fe'),
    "interest_init_none": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '21000000000000000000000000000000000000000000000000000000000000000000f401'),
    "hook_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '240002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20210000000000000000000000000000000000000000000000000000000000000000'),
    "metadata_pointer_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '2700000000000000000000000000000000000000000000000000000000000000000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "pausable_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w', '2c0002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021'),
    "metadata_init": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2 3 4+s', 'd2e11ea258b84d8d0400000054c3b66b02000000544b0c00000068747470733a2f2f782e696f'),
    "metadata_update_name": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', 'dde9312db5cadcc8000400000076c3a56c'),
    "metadata_update_symbol": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', 'dde9312db5cadcc8010400000076c3a56c'),
    "metadata_update_uri": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', 'dde9312db5cadcc8020400000076c3a56c'),
    "metadata_update_key": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', 'dde9312db5cadcc80305000000636f6c6f720400000076c3a56c'),
    "metadata_remove": ('TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '1+w 2+s', 'ea122038598d25b50105000000636f6c6f72'),
    "ata_recover": ('ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL', 'Dr2sdabBV8M3uxuwZA31tqupw2r7b4eob6guwghQdtn6+w 3 2oiYQQmHvFKGFd4wxavTcMGUoiFJnANrRGCvHBhWn37k+w 4gvHVgWhqV6BcfwhmBRCc2VjW9m1R13zrQbbCUqm4FUC 2 1+sw TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb', '02'),
    "stake_init": ('Stake11111111111111111111111111111111111111', '1+w rent', '0000000002030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f2021030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f202122fbffffffffffffff09000000000000000405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20212223'),
    "stake_authorize": ('Stake11111111111111111111111111111111111111', '1+w clock 2+s', '01000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20212201000000'),
    "stake_authorize_custodian": ('Stake11111111111111111111111111111111111111', '1+w clock 2+s 4+s', '01000000030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20212200000000'),
    "stake_delegate": ('Stake11111111111111111111111111111111111111', '1+w 3 clock history StakeConfig11111111111111111111111111111111 2+s', '02000000'),
    "stake_split": ('Stake11111111111111111111111111111111111111', '1+w 3+w 2+s', '03000000e803000000000000'),
    "stake_withdraw": ('Stake11111111111111111111111111111111111111', '1+w 3+w clock history 2+s', '04000000e803000000000000'),
    "stake_withdraw_custodian": ('Stake11111111111111111111111111111111111111', '1+w 3+w clock history 2+s 4+s', '04000000e803000000000000'),
    "stake_deactivate": ('Stake11111111111111111111111111111111111111', '1+w clock 2+s', '05000000'),
    "stake_merge": ('Stake11111111111111111111111111111111111111', '1+w 2+w clock history 3+s', '07000000'),
    "alt_create": ('AddressLookupTab1e1111111111111111111111111', 'GTwxfFnHEkwaDSVsdWTqVG8aMxu1g9KPXst5KP2EgqFC+w 1+s 2+sw system', '000000000903000000000000fd'),
    "alt_freeze": ('AddressLookupTab1e1111111111111111111111111', '1+w 2+s', '01000000'),
    "alt_extend": ('AddressLookupTab1e1111111111111111111111111', '1+w 2+s 3+sw system', '0200000001000000000000000405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20212223'),
    "alt_deactivate": ('AddressLookupTab1e1111111111111111111111111', '1+w 2+s', '03000000'),
    "alt_close": ('AddressLookupTab1e1111111111111111111111111', '1+w 2+s 3+w', '04000000'),
}
# fmt: on

LOCKUP = programs.Lockup(unix_timestamp=-5, epoch=9, custodian=D)
STAKER = programs.StakeAuthorize.STAKER
WITHDRAWER = programs.StakeAuthorize.WITHDRAWER


def _multisig_variants(name: str, builder, *args) -> dict:
    return {
        name: lambda: builder(*args),
        f"{name}_ms": lambda: builder(*args, **CLASSIC_MULTISIG),
    }


BUILDERS = {
    "sys_transfer": lambda: system.transfer(A, B, 1000),
    "sys_create": lambda: system.create_account(A, B, 1000, 165, C),
    "sys_create_seed": lambda: system.create_account_with_seed(
        A, B, C, "sé", 1000, 9, D
    ),
    "sys_assign": lambda: system.assign(A, B),
    "sys_assign_seed": lambda: system.assign_with_seed(A, B, "ab", C),
    "sys_allocate": lambda: system.allocate(A, 77),
    "sys_allocate_seed": lambda: system.allocate_with_seed(A, B, "ab", 77, C),
    "sys_transfer_seed": lambda: system.transfer_with_seed(A, B, "ab", C, D, 1000),
    "nonce_advance": lambda: system.advance_nonce_account(A, B),
    "nonce_withdraw": lambda: system.withdraw_nonce_account(A, B, C, 1000),
    "nonce_init": lambda: system.initialize_nonce_account(A, B),
    "nonce_authorize": lambda: system.authorize_nonce_account(A, B, C),
    "cb_heap": lambda: compute_budget.request_heap_frame(65536),
    "cb_limit": lambda: compute_budget.set_compute_unit_limit(12345),
    "cb_price": lambda: compute_budget.set_compute_unit_price(12345),
    "tok_init_mint": lambda: token.initialize_mint(A, 6, B, C),
    "tok_init_account": lambda: token.initialize_account(A, B, C),
    "tok_init_multisig": lambda: token.initialize_multisig(
        A, [pk(6), pk(7)], 2, rent_sysvar=True
    ),
    "tok_transfer": lambda: token.transfer(A, B, C, 1000, **CLASSIC_MULTISIG),
    "tok_transfer_checked": lambda: token.transfer_checked(
        A, B, C, D, 1000, 9, **CLASSIC_MULTISIG
    ),
    "tok_approve": lambda: token.approve(A, B, C, 1000, **CLASSIC_MULTISIG),
    "tok_approve_checked": lambda: token.approve_checked(
        A, B, C, D, 1000, 9, **CLASSIC_MULTISIG
    ),
    "tok_revoke": lambda: token.revoke(A, B, **CLASSIC_MULTISIG),
    "tok_set_authority": lambda: token.set_authority(A, B, 2, C, **CLASSIC_MULTISIG),
    "tok_mint_to": lambda: token.mint_to(A, B, C, 1000, **CLASSIC_MULTISIG),
    "tok_mint_to_checked": lambda: token.mint_to_checked(
        A, B, C, 1000, 9, **CLASSIC_MULTISIG
    ),
    "tok_burn": lambda: token.burn(A, B, C, 1000, **CLASSIC_MULTISIG),
    "tok_burn_checked": lambda: token.burn_checked(
        A, B, C, 1000, 9, **CLASSIC_MULTISIG
    ),
    "tok_close": lambda: token.close_account(A, B, C, **CLASSIC_MULTISIG),
    "tok_freeze": lambda: token.freeze_account(A, B, C, **CLASSIC_MULTISIG),
    "tok_thaw": lambda: token.thaw_account(A, B, C, **CLASSIC_MULTISIG),
    "tok_sync": lambda: token.sync_native(A),
    "ata_create_idempotent": lambda: token.create_associated_token_account(A, B, C),
    "initialize_mint2": lambda: token.initialize_mint2(A, 6, B, **T22),
    "initialize_mint2_freeze": lambda: token.initialize_mint2(A, 6, B, C, **T22),
    "initialize_account2": lambda: token.initialize_account2(A, B, C, **T22),
    "initialize_account3": lambda: token.initialize_account3(A, B, C, **T22),
    "initialize_multisig2": lambda: token.initialize_multisig(
        A, [pk(6), pk(7)], 2, **T22
    ),
    "set_authority_none": lambda: token.set_authority(A, B, 16, None, **T22),
    "mint_close_authority": lambda: token.initialize_mint_close_authority(A, B),
    "mint_close_authority_none": lambda: token.initialize_mint_close_authority(A, None),
    "immutable_owner": lambda: token.initialize_immutable_owner(A),
    "non_transferable": lambda: token.initialize_non_transferable_mint(A),
    "permanent_delegate": lambda: token.initialize_permanent_delegate(A, B),
    "fee_init": lambda: token.initialize_transfer_fee_config(A, B, None, 250, 1 << 40),
    "fee_harvest": lambda: token.harvest_withheld_tokens_to_mint(A, [B, C]),
    "default_state_init": lambda: token.initialize_default_account_state(
        A, TokenAccountState.FROZEN
    ),
    "interest_init": lambda: token.initialize_interest_bearing_mint(A, B, -300),
    "interest_init_none": lambda: token.initialize_interest_bearing_mint(A, None, 500),
    "hook_init": lambda: token.initialize_transfer_hook(A, B, None),
    "metadata_pointer_init": lambda: token.initialize_metadata_pointer(A, None, B),
    "pausable_init": lambda: token.initialize_pausable_config(A, B),
    "metadata_init": lambda: token.initialize_token_metadata(
        C, B, D, "Tök", "TK", "https://x.io", metadata=A
    ),
    "metadata_update_name": lambda: token.update_token_metadata_field(
        A, B, "name", "vål"
    ),
    "metadata_update_symbol": lambda: token.update_token_metadata_field(
        A, B, "symbol", "vål"
    ),
    "metadata_update_uri": lambda: token.update_token_metadata_field(
        A, B, "uri", "vål"
    ),
    "metadata_update_key": lambda: token.update_token_metadata_field(
        A, B, "color", "vål"
    ),
    "metadata_remove": lambda: token.remove_token_metadata_key(A, B, "color"),
    **_multisig_variants(
        "fee_transfer", token.transfer_checked_with_fee, A, B, C, D, 1000, 6, 25
    ),
    **_multisig_variants(
        "fee_withdraw_mint", token.withdraw_withheld_tokens_from_mint, A, B, C
    ),
    **_multisig_variants(
        "fee_withdraw_accounts",
        token.withdraw_withheld_tokens_from_accounts,
        A,
        B,
        C,
        [D, E],
    ),
    **_multisig_variants(
        "default_state_update",
        token.update_default_account_state,
        A,
        B,
        TokenAccountState.INITIALIZED,
    ),
    **_multisig_variants("memo_on", token.enable_required_memo_transfers, A, B),
    **_multisig_variants("memo_off", token.disable_required_memo_transfers, A, B),
    **_multisig_variants("cpi_on", token.enable_cpi_guard, A, B),
    **_multisig_variants("cpi_off", token.disable_cpi_guard, A, B),
    **_multisig_variants(
        "interest_update", token.update_interest_bearing_mint_rate, A, B, -300
    ),
    **_multisig_variants("pause", token.pause_mint, A, B),
    **_multisig_variants("resume", token.resume_mint, A, B),
    "stake_init": lambda: programs.initialize_stake(
        A, programs.Authorized(B, C), LOCKUP
    ),
    "stake_authorize": lambda: programs.authorize_stake(A, B, C, WITHDRAWER),
    "stake_authorize_custodian": lambda: programs.authorize_stake(A, B, C, STAKER, D),
    "stake_delegate": lambda: programs.delegate_stake(A, B, C),
    "stake_split": lambda: programs.split_stake(A, B, C, 1000),
    "stake_withdraw": lambda: programs.withdraw_stake(A, B, C, 1000),
    "stake_withdraw_custodian": lambda: programs.withdraw_stake(A, B, C, 1000, D),
    "stake_deactivate": lambda: programs.deactivate_stake(A, B),
    "stake_merge": lambda: programs.merge_stake(A, B, C),
    "alt_create": lambda: programs.create_lookup_table(A, B, 777)[0],
    "alt_freeze": lambda: programs.freeze_lookup_table(A, B),
    "alt_extend": lambda: programs.extend_lookup_table(A, B, [D], C),
    "alt_deactivate": lambda: programs.deactivate_lookup_table(A, B),
    "alt_close": lambda: programs.close_lookup_table(A, B, C),
}


def _recover_nested() -> Instruction:
    wallet, owner_mint, nested_mint = A, B, C
    owner_ata = get_associated_token_address(wallet, owner_mint, TOKEN_2022_PROGRAM_ID)
    return token.recover_nested_associated_token_account(
        get_associated_token_address(owner_ata, nested_mint, TOKEN_2022_PROGRAM_ID),
        nested_mint,
        get_associated_token_address(wallet, nested_mint, TOKEN_2022_PROGRAM_ID),
        owner_ata,
        owner_mint,
        wallet,
        **T22,
    )


BUILDERS["ata_recover"] = _recover_nested


def test_every_vector_has_a_builder() -> None:
    assert BUILDERS.keys() == VECTORS.keys()


@pytest.mark.parametrize("name", VECTORS)
def test_instruction_matches_reference_vector(name: str) -> None:
    program_id, metas, data = VECTORS[name]
    instruction = BUILDERS[name]()
    expected = []
    for meta in metas.split():
        key, _, flags = meta.partition("+")
        if key.isdigit():
            public_key = pk(int(key))
        else:
            public_key = NAMED_KEYS.get(key) or PublicKey(key)
        expected.append((public_key, "s" in flags, "w" in flags))

    assert str(instruction.program_id) == program_id
    assert [
        (meta.public_key, meta.is_signer, meta.is_writable) for meta in instruction.keys
    ] == expected
    assert instruction.data.hex() == data


# Lengths from ``ExtensionType::try_calculate_account_len`` in the Rust interface.
EXTENSION_LENGTHS = {
    1: 108, 2: 8, 3: 32, 4: 65, 5: 295, 6: 1, 7: 0, 8: 1, 9: 0, 10: 52, 11: 1,
    12: 32, 13: 0, 14: 64, 15: 1, 16: 129, 17: 64, 18: 64, 20: 64, 21: 80, 22: 64,
    23: 72, 24: 196, 25: 56, 26: 33, 27: 0, 28: 32,
}  # fmt: skip


@pytest.mark.parametrize(("type_id", "length"), EXTENSION_LENGTHS.items())
def test_extension_lengths_match_the_interface(type_id: int, length: int) -> None:
    assert get_mint_len([type_id]) == 166 + 4 + length
    assert get_account_len([type_id]) == 166 + 4 + length


def test_account_length_avoids_multisig_size_and_counts_types_once() -> None:
    extensions = [
        Ext.TRANSFER_FEE_CONFIG,
        Ext.MINT_CLOSE_AUTHORITY,
        Ext.PERMANENT_DELEGATE,
        Ext.DEFAULT_ACCOUNT_STATE,
    ]
    # 166 + 112 + 36 + 36 + 5 is exactly the 355-byte multisig length.
    assert get_mint_len(extensions) == 357
    assert get_mint_len([Ext.MINT_CLOSE_AUTHORITY] * 2) == 202
    assert get_account_len([Ext.IMMUTABLE_OWNER, 7]) == 170
    with pytest.raises(ValueError, match="variable-length"):
        get_mint_len([Ext.TOKEN_METADATA])


def _token_account_data(mint: PublicKey, owner: PublicKey, amount: int) -> bytes:
    return (
        bytes(mint)
        + bytes(owner)
        + struct.pack("<Q", amount)
        + bytes(36)
        + b"\x01"
        + bytes(12 + 8 + 36)
    )


def test_multisig_crafted_as_token_account_is_rejected() -> None:
    # m=1, n=11, initialized=1, then attacker-chosen signer keys.
    mint = PublicKey(b"\x01\x0b\x01" + bytes(range(29)))
    crafted = (_token_account_data(mint, A, 10**18) + b"\x02").ljust(355, b"\0")
    with pytest.raises(ValueError, match="multisig"):
        parse_token_account(crafted, TOKEN_2022_PROGRAM_ID)
    with pytest.raises(ValueError, match="multisig"):
        parse_mint(bytes(165) + b"\x01" + bytes(189), TOKEN_2022_PROGRAM_ID)


def test_extension_decoders_reject_wrong_type_and_length() -> None:
    hook = TLVExtension(Ext.TRANSFER_HOOK, bytes(A) + bytes(B))
    with pytest.raises(ValueError, match="METADATA_POINTER"):
        parse_metadata_pointer(hook)
    with pytest.raises(ValueError, match="TRANSFER_FEE_CONFIG"):
        parse_transfer_fee_config(TLVExtension(Ext.TOKEN_METADATA, bytes(108)))
    with pytest.raises(ValueError, match="TOKEN_METADATA"):
        parse_token_metadata(hook)
    for size in (0, 63, 65):
        with pytest.raises(ValueError, match="64 bytes"):
            parse_metadata_pointer(bytes(size))
    for size in (0, 107, 109):
        with pytest.raises(ValueError, match="108 bytes"):
            parse_transfer_fee_config(bytes(size))


def test_decoders_raise_value_error_for_every_truncation() -> None:
    writer = BorshWriter().write_pubkey(A).write_pubkey(B)
    writer.write_string("Name").write_string("SYM").write_string("uri").write_u32(1)
    metadata = writer.write_string("key").write_string("value").to_bytes()
    assert parse_token_metadata(metadata).additional_metadata == (("key", "value"),)
    account = _token_account_data(A, B, 5)
    nonce = struct.pack("<II", 1, 1) + bytes(72)
    mint = bytes(45) + b"\x01" + bytes(36)
    tlv = struct.pack("<HH", Ext.TOKEN_METADATA, len(metadata)) + metadata
    extended = mint + bytes(83) + b"\x01" + tlv
    assert parse_mint(extended, TOKEN_2022_PROGRAM_ID).extensions[0].data == metadata

    for decoder, data in (
        (parse_token_metadata, metadata),
        (parse_token_account, account),
        (parse_mint, mint),
        (NonceAccount.from_account_data, nonce),
    ):
        for size in range(len(data)):
            with pytest.raises(ValueError):
                decoder(data[:size])
    for size in range(1, len(tlv)):
        with pytest.raises(ValueError):
            parse_tlv_extensions(tlv[:size])
    with pytest.raises(ValueError):
        parse_token_metadata(metadata[:-13] + b"\xff\xff\xff\xff")


def test_token_amount_exponents_are_bounded() -> None:
    assert token_amount_to_base_units("0e999999999", 6) == 0
    assert token_amount_to_base_units("18446744073709551615", 0) == 2**64 - 1
    assert token_amount_to_base_units("1.500000000", 1) == 15
    for amount in ("1e999999", "1e999999999", "18446744073709551616"):
        with pytest.raises(ValueError, match="64-bit"):
            token_amount_to_base_units(amount, 0)
    # This used to underflow the decimal context and silently become zero.
    with pytest.raises(ValueError, match="decimal places"):
        token_amount_to_base_units("1e-999999999", 6)


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("write_u8", 256),
        ("write_i8", 128),
        ("write_u16", -1),
        ("write_i16", 32768),
        ("write_u32", 2**32),
        ("write_i32", 2**31),
        ("write_u64", 2**64),
        ("write_i64", 2**63),
        ("write_u128", 2**128),
        ("write_i128", 2**127),
        ("write_f32", 1e39),
        ("write_f32", float("nan")),
        ("write_f64", float("nan")),
    ],
)
def test_borsh_writer_rejects_unrepresentable_values(method: str, value) -> None:
    writer = BorshWriter()
    with pytest.raises(ValueError):
        getattr(writer, method)(value)
    assert writer.to_bytes() == b""


def test_borsh_reader_stays_inside_the_buffer() -> None:
    with pytest.raises(ValueError, match="offset"):
        BorshReader(b"abcd", -1)
    with pytest.raises(ValueError, match="offset"):
        BorshReader(b"abcd", 5)
    reader = BorshReader(b"abcd", 2)
    with pytest.raises(ValueError, match="negative"):
        reader.read_fixed_bytes(-2)
    assert reader.offset == 2
    with pytest.raises(ValueError, match="NaN"):
        BorshReader(bytes.fromhex("0000c07f")).read_f32()
    with pytest.raises(ValueError, match="NaN"):
        BorshReader(bytes.fromhex("000000000000f87f")).read_f64()
    with pytest.raises(ValueError, match="zero-sized"):
        BorshReader(b"\xff\xff\xff\xff").read_vec(lambda _: None)
    assert BorshReader(b"\x02\0\0\0\x07\x08").read_vec(BorshReader.read_u8) == [7, 8]


def test_stake_lockup_range_errors_are_value_errors() -> None:
    authorized = programs.Authorized(A, B)
    for lockup in (
        programs.Lockup(unix_timestamp=2**63),
        programs.Lockup(epoch=2**64),
        programs.Lockup(epoch=-1),
    ):
        with pytest.raises(ValueError, match="64-bit"):
            programs.initialize_stake(C, authorized, lockup)


def _pay_client(pre: list, post_amount: str, *, owner: PublicKey = B) -> Client:
    sender = Keypair()
    destination = get_associated_token_address(B, C)
    payment = token.transfer_checked(
        get_associated_token_address(sender.public_key, C),
        C,
        destination,
        sender.public_key,
        1_000_000,
        6,
    )
    payment.keys.append(AccountMeta(D, False, False))
    message = Transaction(
        fee_payer=sender.public_key,
        signers=[sender],
        recent_blockhash=str(E),
        instructions=[
            token.create_associated_token_account(sender.public_key, B, C),
            payment,
        ],
    )._message_and_signatures()
    index = message.account_keys.index(destination)

    def balance(amount: str) -> dict:
        return {
            "accountIndex": index,
            "mint": str(C),
            "owner": str(owner),
            "programId": str(TOKEN_PROGRAM_ID),
            "uiTokenAmount": {"amount": amount, "decimals": 6},
        }

    meta = SimpleNamespace(
        err=None,
        loaded_writable_addresses=[],
        loaded_readonly_addresses=[],
        pre_token_balances=[balance(amount) for amount in pre],
        post_token_balances=[balance(post_amount)] if post_amount else [],
    )
    response = SimpleNamespace(meta=meta, transaction=SimpleNamespace(message=message))
    return SimpleNamespace(get_transaction=lambda *args, **kwargs: response)


PAY_FIELDS = {
    "recipient": B,
    "amount": Decimal("1"),
    "spl_token": C,
    "reference": D,
}


def test_validate_transfer_accepts_account_created_in_same_transaction() -> None:
    assert validate_transfer(_pay_client([], "1000000"), "signature", PAY_FIELDS)


def test_validate_transfer_still_rejects_bad_token_balances() -> None:
    for client, message in (
        (_pay_client([], "999999"), "requested token amount"),
        (_pay_client(["1"], "1000000"), "requested token amount"),
        (_pay_client([], "1000000", owner=A), "wrong owner"),
        (_pay_client(["0"], ""), "post token balance"),
        (_pay_client(["0", "0"], "1000000"), "pre token balance"),
    ):
        with pytest.raises(ValueError, match=message):
            validate_transfer(client, "signature", PAY_FIELDS)


def test_fetch_transaction_reports_deeply_nested_json_as_invalid() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"[" * 16_000)
    )
    with (
        httpx.Client(transport=transport) as http,
        pytest.raises(ValueError, match="not valid JSON"),
    ):
        fetch_transaction(
            SimpleNamespace(), A, "https://example.com/pay", http_client=http
        )


# ============================================================================
# Live validator tests: SOLATHON_RUN_LIVE_TESTS=1 pytest -m live
# ============================================================================

live = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("SOLATHON_RUN_LIVE_TESTS") != "1"
        or shutil.which("solana-test-validator") is None,
        reason="Set SOLATHON_RUN_LIVE_TESTS=1 with solana-test-validator installed",
    ),
]


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    ledger = tmp_path_factory.mktemp("ledger")
    process = subprocess.Popen(
        ["solana-test-validator", "--reset", "--quiet", "--ledger", str(ledger)]
        + ["--rpc-port", "28899", "--faucet-port", "29900"]
        + ["--gossip-port", "28000", "--dynamic-port-range", "28001-28030"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    payer = Keypair()
    try:
        with Client("http://127.0.0.1:28899", local=True, timeout=5.0) as client:
            deadline = time.monotonic() + 60
            while not client.is_connected():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("solana-test-validator did not start")
                time.sleep(0.3)
            airdrop = client.request_airdrop(payer.public_key, 100 * 10**9)
            client.confirm_transaction(airdrop, commitment="confirmed", timeout=30.0)

            def send(instructions: list[Instruction], *signers: Keypair) -> str:
                return client.send_and_confirm_transaction(
                    Transaction(
                        fee_payer=payer.public_key,
                        signers=[payer, *signers],
                        instructions=instructions,
                    ),
                    commitment="confirmed",
                    options={"preflightCommitment": "confirmed"},
                    poll_interval=0.2,
                )

            yield SimpleNamespace(client=client, payer=payer, send=send)
    finally:
        process.terminate()
        process.wait(timeout=15)


def _new_mint(chain, space: int, setup, *, extra_lamports: int = 0) -> PublicKey:
    """Create a mint of exactly ``space`` bytes, which InitializeMint2 enforces."""
    mint, payer = Keypair(), chain.payer.public_key
    address = mint.public_key
    rent = chain.client.get_minimum_balance_for_rent_exemption(space)
    chain.send(
        [
            system.create_account(
                payer, address, rent + extra_lamports, space, TOKEN_2022_PROGRAM_ID
            ),
            *setup(address),
            token.initialize_mint2(address, 6, payer, payer, **T22),
        ],
        mint,
    )
    return address


def _mint_state(chain, mint: PublicKey) -> token.TokenMint:
    info = chain.client.get_account_info(mint, commitment="confirmed")
    return parse_mint(base64.b64decode(info.data[0]), TOKEN_2022_PROGRAM_ID)


def _account_state(chain, account: PublicKey, program_id=TOKEN_2022_PROGRAM_ID):
    info = chain.client.get_account_info(account, commitment="confirmed")
    return parse_token_account(base64.b64decode(info.data[0]), program_id)


class TestLive:
    pytestmark = live

    def test_extension_space_is_accepted_on_chain(self, chain) -> None:
        payer = chain.payer.public_key

        def collision(mint):
            return [
                token.initialize_transfer_fee_config(mint, payer, payer, 100, 50),
                token.initialize_mint_close_authority(mint, payer),
                token.initialize_permanent_delegate(mint, payer),
                token.initialize_default_account_state(
                    mint, TokenAccountState.INITIALIZED
                ),
            ]

        types = [
            Ext.TRANSFER_FEE_CONFIG,
            Ext.MINT_CLOSE_AUTHORITY,
            Ext.PERMANENT_DELEGATE,
            Ext.DEFAULT_ACCOUNT_STATE,
        ]
        state = _mint_state(chain, _new_mint(chain, get_mint_len(types), collision))
        assert {extension.type_id for extension in state.extensions} == set(types)
        with pytest.raises(RPCRequestError, match="(?i)invalid account data"):
            _new_mint(chain, 355, collision)

        def confidential(mint):
            keys = [AccountMeta(mint, False, True)]
            program = TOKEN_2022_PROGRAM_ID
            return [
                token.initialize_transfer_fee_config(mint, payer, payer, 100, 50),
                Instruction(keys, program, b"\x1b\0" + bytes(payer) + bytes(33)),
                Instruction(keys, program, b"\x25\0" + bytes(payer) + bytes(32)),
            ]

        types = [
            Ext.TRANSFER_FEE_CONFIG,
            Ext.CONFIDENTIAL_TRANSFER_MINT,
            Ext.CONFIDENTIAL_TRANSFER_FEE_CONFIG,
        ]
        state = _mint_state(chain, _new_mint(chain, get_mint_len(types), confidential))
        assert len(state.get_extension(types[-1]).data) == 129

    def test_token_2022_extension_instructions(self, chain) -> None:
        payer = chain.payer.public_key
        types = [
            Ext.INTEREST_BEARING_CONFIG,
            Ext.DEFAULT_ACCOUNT_STATE,
            Ext.TRANSFER_HOOK,
            Ext.METADATA_POINTER,
            Ext.PAUSABLE,
        ]
        mint = _new_mint(
            chain,
            get_mint_len(types),
            lambda mint: [
                token.initialize_interest_bearing_mint(mint, payer, -300),
                token.initialize_default_account_state(mint, TokenAccountState.FROZEN),
                token.initialize_transfer_hook(mint, payer, None),
                token.initialize_metadata_pointer(mint, payer, mint),
                token.initialize_pausable_config(mint, payer),
            ],
            extra_lamports=10**8,
        )
        ata = get_associated_token_address(payer, mint, TOKEN_2022_PROGRAM_ID)
        chain.send(
            [
                token.initialize_token_metadata(mint, payer, payer, "Tök", "T", "u"),
                token.update_token_metadata_field(mint, payer, "color", "red"),
                token.update_token_metadata_field(mint, payer, "size", "big"),
                token.remove_token_metadata_key(mint, payer, "color"),
                token.update_interest_bearing_mint_rate(mint, payer, 250),
                token.create_associated_token_account(payer, payer, mint, **T22),
                token.thaw_account(ata, mint, payer, **T22),
                token.update_default_account_state(
                    mint, payer, TokenAccountState.INITIALIZED
                ),
                token.pause_mint(mint, payer),
            ]
        )
        state = _mint_state(chain, mint)
        metadata = parse_token_metadata(state.get_extension(Ext.TOKEN_METADATA))
        assert metadata.name == "Tök"
        assert metadata.additional_metadata == (("size", "big"),)
        pointer = parse_metadata_pointer(state.get_extension(Ext.METADATA_POINTER))
        assert (pointer.authority, pointer.metadata_address) == (payer, mint)
        interest = state.get_extension(Ext.INTEREST_BEARING_CONFIG).data
        assert interest[-2:] == struct.pack("<h", 250)
        assert state.get_extension(Ext.DEFAULT_ACCOUNT_STATE).data == b"\x01"
        assert state.get_extension(Ext.PAUSABLE).data == bytes(payer) + b"\x01"

        chain.send(
            [
                token.resume_mint(mint, payer),
                token.mint_to_checked(mint, ata, payer, 7, 6, **T22),
            ]
        )
        account = _account_state(chain, ata)
        assert account.amount == 7 and account.has_extension(Ext.IMMUTABLE_OWNER)

    def test_account_extensions_and_fee_withdrawal(self, chain) -> None:
        payer = chain.payer.public_key
        mint = _new_mint(
            chain,
            get_mint_len([Ext.TRANSFER_FEE_CONFIG]),
            lambda mint: [
                token.initialize_transfer_fee_config(mint, payer, payer, 101, 50)
            ],
        )
        source, target = Keypair(), Keypair()
        types = [
            Ext.TRANSFER_FEE_AMOUNT,
            Ext.IMMUTABLE_OWNER,
            Ext.MEMO_TRANSFER,
            Ext.CPI_GUARD,
        ]
        space = get_account_len(types)
        rent = chain.client.get_minimum_balance_for_rent_exemption(space)
        for account in (source, target):
            address = account.public_key
            chain.send(
                [
                    system.create_account(
                        payer, address, rent, space, TOKEN_2022_PROGRAM_ID
                    ),
                    token.initialize_immutable_owner(address),
                    token.initialize_account3(address, mint, payer, **T22),
                    token.enable_required_memo_transfers(address, payer),
                    token.enable_cpi_guard(address, payer),
                ],
                account,
            )
        source, target = source.public_key, target.public_key
        state = _account_state(chain, target)
        assert {extension.type_id for extension in state.extensions} == set(types)
        fee = token.calculate_transfer_fee(1001, 101, 50)
        assert fee == 11
        chain.send(
            [
                token.mint_to(mint, source, payer, 5000, **T22),
                token.disable_required_memo_transfers(target, payer),
                token.disable_cpi_guard(target, payer),
                token.transfer_checked_with_fee(
                    source, mint, target, payer, 1001, 6, fee
                ),
                token.withdraw_withheld_tokens_from_accounts(
                    mint, target, payer, [target]
                ),
            ]
        )
        state = _account_state(chain, target)
        assert state.amount == 1001
        assert state.get_extension(Ext.MEMO_TRANSFER).data == b"\0"
        assert state.get_extension(Ext.CPI_GUARD).data == b"\0"

    def test_recover_nested_and_pay_into_new_account(self, chain) -> None:
        payer, recipient, reference = chain.payer.public_key, Keypair(), Keypair()
        mint = _new_mint(chain, get_mint_len(), lambda mint: [])
        ata = get_associated_token_address(payer, mint, TOKEN_2022_PROGRAM_ID)
        nested = get_associated_token_address(ata, mint, TOKEN_2022_PROGRAM_ID)
        chain.send(
            [
                token.create_associated_token_account(payer, payer, mint, **T22),
                token.create_associated_token_account(
                    payer, ata, mint, idempotent=False, **T22
                ),
                token.mint_to(mint, nested, payer, 3_000_000, **T22),
                token.recover_nested_associated_token_account(
                    nested, mint, ata, ata, mint, payer, **T22
                ),
            ]
        )
        assert _account_state(chain, ata).amount == 3_000_000

        destination = get_associated_token_address(
            recipient.public_key, mint, TOKEN_2022_PROGRAM_ID
        )
        payment = token.transfer_checked(
            ata, mint, destination, payer, 1_250_000, 6, **T22
        )
        payment.keys.append(AccountMeta(reference.public_key, False, False))
        signature = chain.send(
            [
                token.create_associated_token_account(
                    payer, recipient.public_key, mint, **T22
                ),
                payment,
            ]
        )
        fields = {
            "recipient": recipient.public_key,
            "amount": Decimal("1.25"),
            "spl_token": mint,
            "reference": reference.public_key,
        }
        validate_transfer(chain.client, signature, fields)
        for change in (
            {"amount": Decimal("1.250001")},
            {"recipient": payer},
            {"reference": payer},
            {"spl_token": pk(9)},
        ):
            with pytest.raises((ValueError, RPCRequestError)):
                validate_transfer(chain.client, signature, {**fields, **change})

    def test_stake_delegate_split_merge_deactivate(self, chain) -> None:
        payer, stake, split = chain.payer.public_key, Keypair(), Keypair()
        votes = chain.client.get_vote_accounts()
        vote = PublicKey((votes["current"] + votes["delinquent"])[0]["votePubkey"])
        rent = chain.client.get_minimum_balance_for_rent_exemption(200)
        chain.send(
            [
                *programs.create_stake_account(
                    payer,
                    stake.public_key,
                    programs.Authorized(payer, payer),
                    5 * 10**9,
                ),
                programs.delegate_stake(stake.public_key, payer, vote),
                system.create_account(
                    payer, split.public_key, rent, 200, programs.STAKE_PROGRAM_ID
                ),
                programs.split_stake(
                    stake.public_key, payer, split.public_key, 2 * 10**9
                ),
            ],
            stake,
            split,
        )
        chain.send(
            [
                programs.merge_stake(stake.public_key, split.public_key, payer),
                programs.deactivate_stake(stake.public_key, payer),
            ]
        )
        balance = chain.client.get_balance(stake.public_key, commitment="confirmed")
        assert balance == 5 * 10**9 + rent
