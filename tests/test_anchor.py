"""Tests for the IDL-driven Anchor client in ``solathon.anchor``.

The fixtures come from outside this library:

* ``ANCHORPY_VECTORS`` decode and encode identically with anchorpy 0.21.
* ``TYPESCRIPT_VECTORS`` and ``PDA_EXPECTED`` come from, or decode and encode
  identically with, the official TypeScript client (@anchor-lang/core 1.2.2).
* ``CLMM_*``, ``DAMM_*``, ``PUMP_*``, ``MARINADE_*``, ``SQUADS_PROPOSAL``,
  ``USDC_MINT`` and ``DRIFT_METADATA_ACCOUNT`` are mainnet data from December 2026.
  Their IDLs are excerpts of the IDLs those programs publish on chain.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import doctest
import json
import struct
import subprocess
import sys
import zlib

import pytest

import solathon.anchor
from solathon import PublicKey
from solathon.anchor import (
    PROGRAM_METADATA_PROGRAM_ID,
    Event,
    Program,
    Some,
    fetch_idl,
    fetch_idl_async,
)
from solathon.borsh import (
    anchor_account_discriminator,
    anchor_event_discriminator,
    anchor_instruction_discriminator,
)
from solathon.core.instructions import AccountMeta
from solathon.core.types.account_info import AccountInfo
from solathon.utils import RPCRequestError

PROGRAM_ID = "Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS"
SQUADS_ID = "SQDS4ep65T869zMMBKyuUq6aD6EgTu8psMjkvj52pCf"
MARINADE_ID = "MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD"
DRIFT_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"

SQUADS_IDL = json.loads(
    r"""{"version":"2.0.0","name":"squads_multisig_program","instructions":[{"name":"multisigCreate","accounts":[{"name":"multisig","isMut":true,"isSigner":false},{"name":"createKey","isMut":false,"isSigner":true},{"name":"creator","isMut":true,"isSigner":true},{"name":"systemProgram","isMut":false,"isSigner":false}],"args":[{"name":"args","type":{"defined":"MultisigCreateArgs"}}]},{"name":"configTransactionCreate","accounts":[{"name":"multisig","isMut":true,"isSigner":false},{"name":"transaction","isMut":true,"isSigner":false},{"name":"creator","isMut":false,"isSigner":true},{"name":"rentPayer","isMut":true,"isSigner":true},{"name":"systemProgram","isMut":false,"isSigner":false}],"args":[{"name":"args","type":{"defined":"ConfigTransactionCreateArgs"}}]},{"name":"proposalApprove","accounts":[{"name":"multisig","isMut":false,"isSigner":false},{"name":"member","isMut":true,"isSigner":true},{"name":"proposal","isMut":true,"isSigner":false}],"args":[{"name":"args","type":{"defined":"ProposalVoteArgs"}}]}],"accounts":[{"name":"Proposal","type":{"kind":"struct","fields":[{"name":"multisig","type":"publicKey"},{"name":"transactionIndex","type":"u64"},{"name":"status","type":{"defined":"ProposalStatus"}},{"name":"bump","type":"u8"},{"name":"approved","type":{"vec":"publicKey"}},{"name":"rejected","type":{"vec":"publicKey"}},{"name":"cancelled","type":{"vec":"publicKey"}}]}}],"errors":[{"code":6000,"name":"DuplicateMember","msg":"Found multiple members with the same pubkey"},{"code":6001,"name":"EmptyMembers","msg":"Members array is empty"}],"types":[{"name":"ConfigTransactionCreateArgs","type":{"kind":"struct","fields":[{"name":"actions","type":{"vec":{"defined":"ConfigAction"}}},{"name":"memo","type":{"option":"string"}}]}},{"name":"MultisigCreateArgs","type":{"kind":"struct","fields":[{"name":"configAuthority","type":{"option":"publicKey"}},{"name":"threshold","type":"u16"},{"name":"members","type":{"vec":{"defined":"Member"}}},{"name":"timeLock","type":"u32"},{"name":"memo","type":{"option":"string"}}]}},{"name":"ProposalVoteArgs","type":{"kind":"struct","fields":[{"name":"memo","type":{"option":"string"}}]}},{"name":"Member","type":{"kind":"struct","fields":[{"name":"key","type":"publicKey"},{"name":"permissions","type":{"defined":"Permissions"}}]}},{"name":"Permissions","type":{"kind":"struct","fields":[{"name":"mask","type":"u8"}]}},{"name":"ConfigAction","type":{"kind":"enum","variants":[{"name":"AddMember","fields":[{"name":"newMember","type":{"defined":"Member"}}]},{"name":"RemoveMember","fields":[{"name":"oldMember","type":"publicKey"}]},{"name":"ChangeThreshold","fields":[{"name":"newThreshold","type":"u16"}]},{"name":"SetTimeLock","fields":[{"name":"newTimeLock","type":"u32"}]},{"name":"AddSpendingLimit","fields":[{"name":"createKey","type":"publicKey"},{"name":"vaultIndex","type":"u8"},{"name":"mint","type":"publicKey"},{"name":"amount","type":"u64"},{"name":"period","type":{"defined":"Period"}},{"name":"members","type":{"vec":"publicKey"}},{"name":"destinations","type":{"vec":"publicKey"}}]},{"name":"RemoveSpendingLimit","fields":[{"name":"spendingLimit","type":"publicKey"}]},{"name":"SetRentCollector","fields":[{"name":"newRentCollector","type":{"option":"publicKey"}}]}]}},{"name":"ProposalStatus","type":{"kind":"enum","variants":[{"name":"Draft","fields":[{"name":"timestamp","type":"i64"}]},{"name":"Active","fields":[{"name":"timestamp","type":"i64"}]},{"name":"Rejected","fields":[{"name":"timestamp","type":"i64"}]},{"name":"Approved","fields":[{"name":"timestamp","type":"i64"}]},{"name":"Executing"},{"name":"Executed","fields":[{"name":"timestamp","type":"i64"}]},{"name":"Cancelled","fields":[{"name":"timestamp","type":"i64"}]}]}},{"name":"Period","type":{"kind":"enum","variants":[{"name":"OneTime"},{"name":"Day"},{"name":"Week"},{"name":"Month"}]}}]}"""
)

MARINADE_IDL = json.loads(
    r"""{"version":"0.1.0","name":"marinade_finance","instructions":[{"name":"changeAuthority","accounts":[{"name":"state","isMut":true,"isSigner":false},{"name":"adminAuthority","isMut":false,"isSigner":true}],"args":[{"name":"data","type":{"defined":"ChangeAuthorityData"}}]},{"name":"liquidUnstake","accounts":[{"name":"state","isMut":true,"isSigner":false},{"name":"msolMint","isMut":true,"isSigner":false},{"name":"liqPoolSolLegPda","isMut":true,"isSigner":false},{"name":"liqPoolMsolLeg","isMut":true,"isSigner":false},{"name":"treasuryMsolAccount","isMut":true,"isSigner":false},{"name":"getMsolFrom","isMut":true,"isSigner":false},{"name":"getMsolFromAuthority","isMut":false,"isSigner":true},{"name":"transferSolTo","isMut":true,"isSigner":false},{"name":"systemProgram","isMut":false,"isSigner":false},{"name":"tokenProgram","isMut":false,"isSigner":false}],"args":[{"name":"msolAmount","type":"u64"}]}],"events":[{"name":"LiquidUnstakeEvent","fields":[{"name":"state","type":"publicKey","index":false},{"name":"msolOwner","type":"publicKey","index":false},{"name":"liqPoolSolBalance","type":"u64","index":false},{"name":"liqPoolMsolBalance","type":"u64","index":false},{"name":"treasuryMsolBalance","type":{"option":"u64"},"index":false},{"name":"userMsolBalance","type":"u64","index":false},{"name":"userSolBalance","type":"u64","index":false},{"name":"msolAmount","type":"u64","index":false},{"name":"msolFee","type":"u64","index":false},{"name":"treasuryMsolCut","type":"u64","index":false},{"name":"solAmount","type":"u64","index":false},{"name":"lpLiquidityTarget","type":"u64","index":false},{"name":"lpMaxFee","type":{"defined":"Fee"},"index":false},{"name":"lpMinFee","type":{"defined":"Fee"},"index":false},{"name":"treasuryCut","type":{"defined":"Fee"},"index":false}]}],"types":[{"name":"ChangeAuthorityData","type":{"kind":"struct","fields":[{"name":"admin","type":{"option":"publicKey"}},{"name":"validatorManager","type":{"option":"publicKey"}},{"name":"operationalSolAccount","type":{"option":"publicKey"}},{"name":"treasuryMsolAccount","type":{"option":"publicKey"}},{"name":"pauseAuthority","type":{"option":"publicKey"}}]}},{"name":"Fee","type":{"kind":"struct","fields":[{"name":"basisPoints","type":"u32"}]}}]}"""
)

ANCHOR_TEST_IDL = json.loads(
    r"""{"address":"id11111111111111111111111111111111111111111","metadata":{"name":"idl","version":"0.1.0","spec":"0.1.0"},"instructions":[{"name":"enm","discriminator":[221,171,236,6,173,71,159,194],"accounts":[{"name":"account","writable":true}],"args":[{"name":"full_enum","type":{"defined":{"name":"FullEnum"}}}]},{"name":"generic","discriminator":[63,235,150,148,7,255,185,159],"accounts":[{"name":"signer","writable":true,"signer":true},{"name":"my_account","writable":true,"pda":{"seeds":[{"kind":"const","value":[103,101,110,101,114,105,99]},{"kind":"account","path":"signer"}]}},{"name":"system_program","address":"11111111111111111111111111111111"}],"args":[{"name":"generic_arg","type":{"defined":{"name":"GenericStruct","generics":[{"kind":"type","type":"u16"},{"kind":"const","value":"4"}]}}}]},{"name":"generic_custom_struct","discriminator":[125,84,254,8,221,52,15,28],"accounts":[{"name":"signer","writable":true,"signer":true},{"name":"my_account","writable":true,"pda":{"seeds":[{"kind":"const","value":[103,101,110,101,114,105,99,67,117,115,116,111,109,83,116,114,117,99,116]},{"kind":"account","path":"signer"}]}},{"name":"system_program","address":"11111111111111111111111111111111"}],"args":[{"name":"generic_arg","type":{"defined":{"name":"GenericStruct","generics":[{"kind":"type","type":{"defined":{"name":"SomeStruct"}}},{"kind":"const","value":"4"}]}}}]},{"name":"primitive_types","discriminator":[14,226,58,237,49,39,28,235],"accounts":[{"name":"account","writable":true}],"args":[{"name":"bool","type":"bool"},{"name":"i8","type":"i8"},{"name":"i16","type":"i16"},{"name":"i32","type":"i32"},{"name":"i64","type":"i64"},{"name":"i128","type":"i128"},{"name":"u8","type":"u8"},{"name":"u16","type":"u16"},{"name":"u32","type":"u32"},{"name":"u64","type":"u64"},{"name":"u128","type":"u128"},{"name":"f32","type":"f32"},{"name":"f64","type":"f64"},{"name":"pubkey","type":"pubkey"}]},{"name":"strct","discriminator":[13,53,186,90,153,185,30,86],"accounts":[{"name":"account","writable":true}],"args":[{"name":"unit","type":{"defined":{"name":"UnitStruct"}}},{"name":"named","type":{"defined":{"name":"idl::NamedStruct"}}},{"name":"tuple","type":{"defined":{"name":"TupleStruct"}}}]},{"name":"type_alias","discriminator":[53,132,17,249,121,194,49,54],"accounts":[{"name":"account","writable":true}],"args":[{"name":"alias_u8","type":"u8"},{"name":"alias_u8_array","type":{"array":["u8",8]}},{"name":"alias_struct","type":{"defined":{"name":"idl::NamedStruct"}}},{"name":"alias_vec_string","type":{"vec":"string"}},{"name":"alias_option_vec_pubkey","type":{"vec":{"option":"pubkey"}}},{"name":"alias_generic_const","type":{"array":["u32",4]}},{"name":"alias_multiple_generics_mixed","type":{"vec":{"array":["bool",2]}}},{"name":"alias_external","type":"i64"}]},{"name":"unsized_types","discriminator":[33,74,7,230,191,140,102,165],"accounts":[{"name":"account","writable":true}],"args":[{"name":"string","type":"string"},{"name":"bytes","type":"bytes"}]}],"accounts":[{"name":"EnumAccount","discriminator":[53,221,43,191,228,94,201,208]},{"name":"GenericAccountCustomStruct","discriminator":[204,114,181,161,45,105,142,20]}],"types":[{"name":"EnumAccount","type":{"kind":"struct","fields":[{"name":"full_enum","type":{"defined":{"name":"FullEnum"}}}]}},{"name":"FullEnum","type":{"kind":"enum","variants":[{"name":"Unit"},{"name":"Named","fields":[{"name":"point_x","type":"u64"},{"name":"point_y","type":"u64"}]},{"name":"Unnamed","fields":["u8","u8","u16","u16"]},{"name":"UnnamedStruct","fields":[{"defined":{"name":"idl::NamedStruct"}}]}]}},{"name":"GenericAccountCustomStruct","type":{"kind":"struct","fields":[{"name":"field","type":{"defined":{"name":"GenericStruct","generics":[{"kind":"type","type":{"defined":{"name":"SomeStruct"}}},{"kind":"const","value":"4"}]}}}]}},{"name":"GenericStruct","generics":[{"kind":"type","name":"T"},{"kind":"const","name":"N","type":"usize"}],"type":{"kind":"struct","fields":[{"name":"arr","type":{"array":[{"generic":"T"},{"generic":"N"}]}},{"name":"sub_field","type":{"defined":{"name":"SubGenericStruct","generics":[{"kind":"const","value":"8"},{"kind":"type","type":{"generic":"T"}},{"kind":"type","type":{"vec":{"option":{"generic":"T"}}}}]}}}]}},{"name":"SomeStruct","type":{"kind":"struct","fields":[{"name":"field","type":"u16"}]}},{"name":"SubGenericStruct","generics":[{"kind":"const","name":"N","type":"usize"},{"kind":"type","name":"T"},{"kind":"type","name":"U"}],"type":{"kind":"struct","fields":[{"name":"sub_arr","type":{"array":[{"generic":"T"},{"generic":"N"}]}},{"name":"another","type":{"generic":"U"}}]}},{"name":"TupleStruct","type":{"kind":"struct","fields":["u64","string"]}},{"name":"UnitStruct","type":{"kind":"struct"}},{"name":"idl::NamedStruct","type":{"kind":"struct","fields":[{"name":"u8","type":"u8"},{"name":"u16","type":"u16"},{"name":"u32","type":"u32"},{"name":"u64","type":"u64"}]}}]}"""
)

CLMM_IDL = json.loads(
    r"""{"address":"CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK","metadata":{"name":"raydium_clmm","version":"0.1.0","spec":"0.1.0"},"instructions":[],"accounts":[{"name":"AmmConfig","discriminator":[218,244,33,104,203,203,43,111]}],"events":[{"name":"SwapEvent","discriminator":[64,198,205,232,38,8,113,226]}],"types":[{"name":"AmmConfig","type":{"kind":"struct","fields":[{"name":"bump","type":"u8"},{"name":"index","type":"u16"},{"name":"owner","type":"pubkey"},{"name":"protocol_fee_rate","type":"u32"},{"name":"trade_fee_rate","type":"u32"},{"name":"tick_spacing","type":"u16"},{"name":"fund_fee_rate","type":"u32"},{"name":"padding_u32","type":"u32"},{"name":"fund_owner","type":"pubkey"},{"name":"padding","type":{"array":["u64",3]}}]}},{"name":"SwapEvent","type":{"kind":"struct","fields":[{"name":"pool_state","type":"pubkey"},{"name":"sender","type":"pubkey"},{"name":"token_account_0","type":"pubkey"},{"name":"token_account_1","type":"pubkey"},{"name":"amount_0","type":"u64"},{"name":"transfer_fee_0","type":"u64"},{"name":"amount_1","type":"u64"},{"name":"transfer_fee_1","type":"u64"},{"name":"zero_for_one","type":"bool"},{"name":"sqrt_price_x64","type":"u128"},{"name":"liquidity","type":"u128"},{"name":"tick","type":"i32"},{"name":"trade_fee_0","type":"u64"},{"name":"trade_fee_1","type":"u64"}]}}]}"""
)

DAMM_IDL = json.loads(
    r"""{"address":"cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG","metadata":{"name":"cp_amm","version":"0.2.6","spec":"0.1.0"},"instructions":[{"name":"swap2","discriminator":[65,75,63,76,235,91,91,136],"accounts":[{"name":"pool_authority","address":"HLnpSz9h2S4hiLQ43rnSD9XkcUThA7B8hQMKmDaiTLcC"},{"name":"pool","writable":true},{"name":"input_token_account","writable":true},{"name":"output_token_account","writable":true},{"name":"token_a_vault","writable":true,"relations":["pool"]},{"name":"token_b_vault","writable":true,"relations":["pool"]},{"name":"token_a_mint"},{"name":"token_b_mint"},{"name":"payer","signer":true},{"name":"token_a_program"},{"name":"token_b_program"},{"name":"referral_token_account","writable":true,"optional":true},{"name":"event_authority"},{"name":"program"}],"args":[{"name":"_params","type":{"defined":{"name":"SwapParameters2"}}}]}],"accounts":[{"name":"Pool","discriminator":[241,154,109,4,17,177,109,188]}],"events":[{"name":"EvtSwap2","discriminator":[189,66,51,168,38,80,117,153]}],"types":[{"name":"BaseFeeInfo","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"data","type":{"array":["u8",32]}}]}},{"name":"BaseFeeStruct","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"base_fee_info","type":{"defined":{"name":"BaseFeeInfo"}}},{"name":"padding_1","type":"u64"}]}},{"name":"DynamicFeeStruct","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"initialized","type":"u8"},{"name":"padding","type":{"array":["u8",7]}},{"name":"max_volatility_accumulator","type":"u32"},{"name":"variable_fee_control","type":"u32"},{"name":"bin_step","type":"u16"},{"name":"filter_period","type":"u16"},{"name":"decay_period","type":"u16"},{"name":"reduction_factor","type":"u16"},{"name":"last_update_timestamp","type":"u64"},{"name":"bin_step_u128","type":"u128"},{"name":"sqrt_price_reference","type":"u128"},{"name":"volatility_accumulator","type":"u128"},{"name":"volatility_reference","type":"u128"}]}},{"name":"EvtSwap2","type":{"kind":"struct","fields":[{"name":"pool","type":"pubkey"},{"name":"trade_direction","type":"u8"},{"name":"collect_fee_mode","type":"u8"},{"name":"has_referral","type":"bool"},{"name":"params","type":{"defined":{"name":"SwapParameters2"}}},{"name":"swap_result","type":{"defined":{"name":"SwapResult2"}}},{"name":"included_transfer_fee_amount_in","type":"u64"},{"name":"included_transfer_fee_amount_out","type":"u64"},{"name":"excluded_transfer_fee_amount_out","type":"u64"},{"name":"current_timestamp","type":"u64"},{"name":"reserve_a_amount","type":"u64"},{"name":"reserve_b_amount","type":"u64"}]}},{"name":"Pool","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"pool_fees","type":{"defined":{"name":"PoolFeesStruct"}}},{"name":"token_a_mint","type":"pubkey"},{"name":"token_b_mint","type":"pubkey"},{"name":"token_a_vault","type":"pubkey"},{"name":"token_b_vault","type":"pubkey"},{"name":"whitelisted_vault","type":"pubkey"},{"name":"padding_0","type":{"array":["u8",32]}},{"name":"liquidity","type":"u128"},{"name":"padding_1","type":"u128"},{"name":"protocol_a_fee","type":"u64"},{"name":"protocol_b_fee","type":"u64"},{"name":"dead_liquidity_fee_checkpoint","type":"u64"},{"name":"padding_2","type":{"array":["u8",8]}},{"name":"sqrt_min_price","type":"u128"},{"name":"sqrt_max_price","type":"u128"},{"name":"sqrt_price","type":"u128"},{"name":"activation_point","type":"u64"},{"name":"activation_type","type":"u8"},{"name":"pool_status","type":"u8"},{"name":"token_a_flag","type":"u8"},{"name":"token_b_flag","type":"u8"},{"name":"collect_fee_mode","type":"u8"},{"name":"pool_type","type":"u8"},{"name":"fee_version","type":"u8"},{"name":"padding_3","type":"u8"},{"name":"fee_a_per_liquidity","type":{"array":["u8",32]}},{"name":"fee_b_per_liquidity","type":{"array":["u8",32]}},{"name":"permanent_lock_liquidity","type":"u128"},{"name":"metrics","type":{"defined":{"name":"PoolMetrics"}}},{"name":"creator","type":"pubkey"},{"name":"token_a_amount","type":"u64"},{"name":"token_b_amount","type":"u64"},{"name":"layout_version","type":"u8"},{"name":"padding_4","type":{"array":["u8",7]}},{"name":"padding_5","type":{"array":["u64",3]}},{"name":"reward_infos","type":{"array":[{"defined":{"name":"RewardInfo"}},2]}}]}},{"name":"PoolFeesStruct","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"base_fee","type":{"defined":{"name":"BaseFeeStruct"}}},{"name":"protocol_fee_percent","type":"u8"},{"name":"padding_0","type":"u8"},{"name":"referral_fee_percent","type":"u8"},{"name":"padding_1","type":{"array":["u8",3]}},{"name":"compounding_fee_bps","type":"u16"},{"name":"dynamic_fee","type":{"defined":{"name":"DynamicFeeStruct"}}},{"name":"init_sqrt_price","type":"u128"}]}},{"name":"PoolMetrics","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"total_lp_a_fee","type":"u128"},{"name":"total_lp_b_fee","type":"u128"},{"name":"total_protocol_a_fee","type":"u64"},{"name":"total_protocol_b_fee","type":"u64"},{"name":"padding_0","type":{"array":["u64",2]}},{"name":"total_position","type":"u64"},{"name":"padding","type":"u64"}]}},{"name":"RewardInfo","serialization":"bytemuck","repr":{"kind":"c"},"type":{"kind":"struct","fields":[{"name":"initialized","type":"u8"},{"name":"reward_token_flag","type":"u8"},{"name":"_padding_0","type":{"array":["u8",6]}},{"name":"dead_liquidity_reward_checkpoint","type":"u64"},{"name":"mint","type":"pubkey"},{"name":"vault","type":"pubkey"},{"name":"funder","type":"pubkey"},{"name":"reward_duration","type":"u64"},{"name":"reward_duration_end","type":"u64"},{"name":"reward_rate","type":"u128"},{"name":"reward_per_token_stored","type":{"array":["u8",32]}},{"name":"last_update_time","type":"u64"},{"name":"cumulative_seconds_with_empty_liquidity_reward","type":"u64"}]}},{"name":"SwapParameters2","type":{"kind":"struct","fields":[{"name":"amount_0","type":"u64"},{"name":"amount_1","type":"u64"},{"name":"swap_mode","type":"u8"}]}},{"name":"SwapResult2","type":{"kind":"struct","fields":[{"name":"included_fee_input_amount","type":"u64"},{"name":"excluded_fee_input_amount","type":"u64"},{"name":"amount_left","type":"u64"},{"name":"output_amount","type":"u64"},{"name":"next_sqrt_price","type":"u128"},{"name":"claiming_fee","type":"u64"},{"name":"protocol_fee","type":"u64"},{"name":"compounding_fee","type":"u64"},{"name":"referral_fee","type":"u64"}]}}]}"""
)

PUMP_IDL = json.loads(
    r"""{"address":"6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P","metadata":{"name":"pump","version":"0.1.0","spec":"0.1.0"},"instructions":[{"name":"buy_exact_quote_in_v2","discriminator":[194,171,28,70,104,77,91,47],"accounts":[{"name":"global","pda":{"seeds":[{"kind":"const","value":[103,108,111,98,97,108]}]}},{"name":"base_mint"},{"name":"quote_mint"},{"name":"base_token_program"},{"name":"quote_token_program"},{"name":"associated_token_program","address":"ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"},{"name":"fee_recipient","writable":true},{"name":"associated_quote_fee_recipient","writable":true,"pda":{"seeds":[{"kind":"account","path":"fee_recipient"},{"kind":"account","path":"quote_token_program"},{"kind":"account","path":"quote_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"buyback_fee_recipient","writable":true},{"name":"associated_quote_buyback_fee_recipient","writable":true,"pda":{"seeds":[{"kind":"account","path":"buyback_fee_recipient"},{"kind":"account","path":"quote_token_program"},{"kind":"account","path":"quote_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"bonding_curve","writable":true,"pda":{"seeds":[{"kind":"const","value":[98,111,110,100,105,110,103,45,99,117,114,118,101]},{"kind":"account","path":"base_mint"}]}},{"name":"associated_base_bonding_curve","writable":true,"pda":{"seeds":[{"kind":"account","path":"bonding_curve"},{"kind":"account","path":"base_token_program"},{"kind":"account","path":"base_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"associated_quote_bonding_curve","writable":true,"pda":{"seeds":[{"kind":"account","path":"bonding_curve"},{"kind":"account","path":"quote_token_program"},{"kind":"account","path":"quote_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"user","writable":true,"signer":true},{"name":"associated_base_user","writable":true},{"name":"associated_quote_user","writable":true},{"name":"creator_vault","writable":true,"pda":{"seeds":[{"kind":"const","value":[99,114,101,97,116,111,114,45,118,97,117,108,116]},{"kind":"account","path":"bonding_curve.creator","account":"BondingCurve"}]}},{"name":"associated_creator_vault","writable":true,"pda":{"seeds":[{"kind":"account","path":"creator_vault"},{"kind":"account","path":"quote_token_program"},{"kind":"account","path":"quote_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"sharing_config","pda":{"seeds":[{"kind":"const","value":[115,104,97,114,105,110,103,45,99,111,110,102,105,103]},{"kind":"account","path":"base_mint"}],"program":{"kind":"const","value":[12,53,255,169,5,90,142,86,141,168,247,188,7,86,21,39,76,241,201,44,164,31,64,0,156,81,106,164,20,194,124,112]}}},{"name":"global_volume_accumulator","pda":{"seeds":[{"kind":"const","value":[103,108,111,98,97,108,95,118,111,108,117,109,101,95,97,99,99,117,109,117,108,97,116,111,114]}]}},{"name":"user_volume_accumulator","writable":true,"pda":{"seeds":[{"kind":"const","value":[117,115,101,114,95,118,111,108,117,109,101,95,97,99,99,117,109,117,108,97,116,111,114]},{"kind":"account","path":"user"}]}},{"name":"associated_user_volume_accumulator","writable":true,"pda":{"seeds":[{"kind":"account","path":"user_volume_accumulator"},{"kind":"account","path":"quote_token_program"},{"kind":"account","path":"quote_mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"fee_config","pda":{"seeds":[{"kind":"const","value":[102,101,101,95,99,111,110,102,105,103]},{"kind":"const","value":[1,86,224,246,147,102,90,207,68,219,21,104,191,23,91,170,81,137,203,151,245,210,255,59,101,93,43,182,253,109,24,176]}],"program":{"kind":"account","path":"fee_program"}}},{"name":"fee_program","address":"pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"},{"name":"system_program","address":"11111111111111111111111111111111"},{"name":"event_authority","pda":{"seeds":[{"kind":"const","value":[95,95,101,118,101,110,116,95,97,117,116,104,111,114,105,116,121]}]}},{"name":"program","address":"6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"}],"args":[{"name":"spendable_quote_in","type":"u64"},{"name":"min_tokens_out","type":"u64"}]}]}"""
)

PDA_IDL = json.loads(
    r"""{"address":"Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS","metadata":{"name":"vault","version":"0.1.0","spec":"0.1.0"},"instructions":[{"name":"open_vault","discriminator":[1,2,3,4,5,6,7,8],"accounts":[{"name":"vault_ata","writable":true,"pda":{"seeds":[{"kind":"account","path":"vault"},{"kind":"const","value":[6,221,246,225,215,101,161,147,217,203,225,70,206,235,121,172,28,180,133,237,95,91,55,145,58,140,245,133,126,255,0,169]},{"kind":"account","path":"mint"}],"program":{"kind":"const","value":[140,151,37,143,78,36,137,241,187,61,16,41,20,142,13,131,11,90,19,153,218,255,16,132,4,142,123,216,219,233,248,89]}}},{"name":"vault","writable":true,"pda":{"seeds":[{"kind":"const","value":[118,97,117,108,116]},{"kind":"account","path":"owner"},{"kind":"arg","path":"vault_id"},{"kind":"arg","path":"params.label"},{"kind":"arg","path":"params.delta"}]}},{"name":"owner","writable":true,"signer":true},{"name":"mint"},{"name":"external_pda","pda":{"seeds":[{"kind":"const","value":[120]},{"kind":"arg","path":"params.tag"},{"kind":"arg","path":"params.key"},{"kind":"arg","path":"wide"}],"program":{"kind":"account","path":"other_program"}}},{"name":"other_program"},{"name":"referrer","writable":true,"signer":true,"optional":true},{"name":"group","accounts":[{"name":"owner","signer":true},{"name":"record","writable":true,"pda":{"seeds":[{"kind":"const","value":[114]},{"kind":"account","path":"owner"}]}},{"name":"inner","accounts":[{"name":"mint"},{"name":"leaf","pda":{"seeds":[{"kind":"account","path":"mint"},{"kind":"arg","path":"raw"}]}}]}]},{"name":"system_program","address":"11111111111111111111111111111111"},{"name":"event_authority","pda":{"seeds":[{"kind":"const","value":[95,95,101,118,101,110,116,95,97,117,116,104,111,114,105,116,121]}]}},{"name":"program"}],"args":[{"name":"vault_id","type":"u64"},{"name":"params","type":{"defined":{"name":"Params"}}},{"name":"wide","type":"u128"},{"name":"raw","type":"bytes"},{"name":"note","type":{"option":"string"}}]}],"types":[{"name":"Params","type":{"kind":"struct","fields":[{"name":"label","type":"string"},{"name":"delta","type":"i16"},{"name":"tag","type":{"array":["u8",4]}},{"name":"key","type":"pubkey"}]}}]}"""
)

PDA_EXPECTED = json.loads(
    r"""[{"data":"01020304050607080807060504030201040000006d61696e0102010203040909090909090909090909090909090909090909090909090909090909090909ffffffffffffffffffffffffffffffff0300000061626300","keys":[["9AQrPCcb12xo2e7eUFBkbwxNPNHTHS36R4fLVVJAD1Hg",false,true],["CkktDkFP5SAVcugERwV6brH7jKGwkk3B2FCXsYNunAUR",false,true],["4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi",true,true],["8qbHbw2BbbTHBW1sbeqakYXVKRQM8Ne7pLK7m6CVfeR",false,false],["6gMNVHyCkMiMTCD4eCyhHEbjSnjm1fMdBbct1Zwc45SF",false,false],["CktRuQ2mttgRGkXJtyksdKHjUdc2C4TgDzyB98oEzy8",false,false],["Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS",false,false],["GgBaCs3NCBuZN12kCJgAW63ydqohFkHEdfdEXBPzLHq",true,false],["AMfLNhscZs8ktNphxCrCuspHXRxJejbpo9RAeat8FbXQ",false,true],["LbUiWL3xVV8hTFYBVdbTNrpDo41NKS6o3LHHuDzjfcY",false,false],["2Hds2dDcNrMvTrcmXHoNjf4n3BTCFuW7PgkSKqEE2iqx",false,false],["11111111111111111111111111111111",false,false],["B93vT9rYdZdXusQ26UURfUxAGTYEm1gQoTUMyQzd7Mfp",false,false],["Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS",false,false]]},{"data":"01020304050607080807060504030201040000006d61696e0102010203040909090909090909090909090909090909090909090909090909090909090909ffffffffffffffffffffffffffffffff0300000061626300","keys":[["9AQrPCcb12xo2e7eUFBkbwxNPNHTHS36R4fLVVJAD1Hg",false,true],["CkktDkFP5SAVcugERwV6brH7jKGwkk3B2FCXsYNunAUR",false,true],["4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi",true,true],["8qbHbw2BbbTHBW1sbeqakYXVKRQM8Ne7pLK7m6CVfeR",false,false],["6gMNVHyCkMiMTCD4eCyhHEbjSnjm1fMdBbct1Zwc45SF",false,false],["CktRuQ2mttgRGkXJtyksdKHjUdc2C4TgDzyB98oEzy8",false,false],["US517G5965aydkZ46HS38QLi7UQiSojurfbQfKCELFx",true,true],["GgBaCs3NCBuZN12kCJgAW63ydqohFkHEdfdEXBPzLHq",true,false],["AMfLNhscZs8ktNphxCrCuspHXRxJejbpo9RAeat8FbXQ",false,true],["LbUiWL3xVV8hTFYBVdbTNrpDo41NKS6o3LHHuDzjfcY",false,false],["2Hds2dDcNrMvTrcmXHoNjf4n3BTCFuW7PgkSKqEE2iqx",false,false],["11111111111111111111111111111111",false,false],["B93vT9rYdZdXusQ26UURfUxAGTYEm1gQoTUMyQzd7Mfp",false,false],["Fg6PaFpoGXkYsidMpWTK6W2BeZ7FEfcYkg476zPFsLnS",false,false]]}]"""
)

ANCHORPY_VECTORS = [
    (
        "ix",
        "config_transaction_create",
        {
            "args": {
                "actions": [
                    {"SetRentCollector": {"new_rent_collector": None}},
                    {
                        "RemoveMember": {
                            "old_member": PublicKey(
                                "5L8sMncMqW416tQvmMGBLHRo9WbLw4foM4HdUSns9cJY"
                            )
                        }
                    },
                    {
                        "RemoveMember": {
                            "old_member": PublicKey(
                                "4zB7w51AUz8n5HNqed3VR7kFwHt1Scav7TwGzccM6Tmr"
                            )
                        }
                    },
                ],
                "memo": "héllo ✓",
            }
        },
        "9bec57e4894b5127030000000600014055ae03104408de75818f4b31e5a3f1e565e5f9e7bc5b8bf93b599cf8534325013b389bec5c6702085c35619454cd06e9fd04868d834ad0f8dc50848f0db140f9010a00000068c3a96c6c6f20e29c93",
    ),
    (
        "ix",
        "multisig_create",
        {
            "args": {
                "config_authority": PublicKey(
                    "Da1xSJLRJfZhq6DnEdXZDmaRiiXJRm28dxv59mQdC77i"
                ),
                "threshold": 1,
                "members": [
                    {
                        "key": PublicKey(
                            "FYPGfdg8sfFoC8EygrDPnYjEzespENBR5tN8TuJozog9"
                        ),
                        "permissions": {"mask": 241},
                    },
                    {
                        "key": PublicKey(
                            "EDbzRAEhGpnjsw9wXaMj2J9bqWPPDrgshc6KpkLfrW3k"
                        ),
                        "permissions": {"mask": 0},
                    },
                    {
                        "key": PublicKey(
                            "Am9ffxuyiXvMoJctbeRWr41mXyJG7488kF6uakvFdLgT"
                        ),
                        "permissions": {"mask": 0},
                    },
                ],
                "time_lock": 4294967295,
                "memo": None,
            }
        },
        "7a4d509f54585ac501bac17d93e71f5af59ffa6c7b3c8caecd65e37e92c93e770314fba50fca13d0b5010003000000d80dcd8d57955b64be3854c41322a97dc4a1dededb7f9856045351879dba0bbef1c46276875f9304f83596c4c4bff03336f302e4e2a762ca97e1549b47405be4db00910889977b0e0443baf374af46aea9205a7a7484f9aad29799cb9e41859f7e7c00ffffffff00",
    ),
    (
        "acc",
        "Proposal",
        {
            "multisig": PublicKey("5vite1LtKHoHT3LbEGfEryrg7BpYGURehN5oJkxZfqyY"),
            "transaction_index": 6,
            "status": "Executing",
            "bump": 8,
            "approved": [
                PublicKey("gdNnaq3jnGCxxd6o8rqFfsZQ5SFpwU6HVTJhu8fs2cp"),
                PublicKey("3aFfoB9uba3yymvt1AuByD4BgJWJKwwFuHzhxS9zsLaj"),
                PublicKey("8dvuGMc2fkzhsx6VvvtH8eo7gWLM4CzRePbhLVqTsFmn"),
            ],
            "rejected": [PublicKey("G9c25BUiLvV9sMKpudRddSCPWjfhbwi1UwYKJfNvqvm9")],
            "cancelled": [
                PublicKey("HiQGmBqsKQC8JCRnSv4Sts4V14fRTPUJS9m63SiBM2Pp"),
                PublicKey("HLgXrDGr8iyJJ3vPnrLDa5EGD93cqZuCzASoyb4Ji5Vg"),
                PublicKey("MkNSgziAzkRLmVYZRoP3YPMsDeBnYBeMiBUKfdPY6JX"),
            ],
        },
        "1a5ebdbb748835214931e567979273d02515362d872f1456b3ff1e3cd537a114ac711db18a8ea61f06000000000000000408030000000a26c816ca941748dcb0b50984ccf19ddb8152d22771015ae80f18909c0f36d1263c20714bd5826e703737013eb6950b63461e12f514dc30cdbb9b3b318b42707177a9eea4e63c3ad6d8f5a9b9a4ef22b887fbbe6c7f98585d5ad67c485cb20d01000000e1138bbfb7dad4b491cfefe2210358fd9fc25edcd71e7d203696976ae11eec6403000000f8561e115616b1d9cade3d43149156ee78482b3000ceef44740dd273ebd99ceff2c5b99b0f8232a130faade79a878c8cef19cb489956455f7dfdd09ef5c07ee70550a78af2d17e032e88559c061e5eeb4d2735e38f4c034ecaf8f490667c97e4",
    ),
]

TYPESCRIPT_VECTORS = [
    (
        "ix",
        "enm",
        {"full_enum": {"Named": {"point_x": 0, "point_y": 18446744073709551615}}},
        "ddabec06ad479fc2010000000000000000ffffffffffffffff",
    ),
    (
        "ix",
        "enm",
        {"full_enum": {"Unnamed": [0, 255, 8, 0]}},
        "ddabec06ad479fc20200ff08000000",
    ),
    ("ix", "enm", {"full_enum": "Unit"}, "ddabec06ad479fc200"),
    (
        "ix",
        "strct",
        {
            "unit": {},
            "named": {"u8": 0, "u16": 7, "u32": 0, "u64": 18446744073709551615},
            "tuple": [0, "abcabcabcabcabc"],
        },
        "0d35ba5a99b91e5600070000000000ffffffffffffffff00000000000000000f000000616263616263616263616263616263",
    ),
    (
        "ix",
        "generic",
        {
            "generic_arg": {
                "arr": [65535, 0, 10173, 5],
                "sub_field": {
                    "sub_arr": [0, 0, 4, 37302, 2957, 0, 65535, 65535],
                    "another": [None, 2, 2],
                },
            }
        },
        "3feb969407ffb99fffff0000bd270500000000000400b6918d0b0000ffffffff0300000000010200010200",
    ),
    (
        "ix",
        "generic_custom_struct",
        {
            "generic_arg": {
                "arr": [{"field": 6684}, {"field": 0}, {"field": 0}, {"field": 65535}],
                "sub_field": {
                    "sub_arr": [
                        {"field": 8},
                        {"field": 65535},
                        {"field": 65535},
                        {"field": 22560},
                        {"field": 0},
                        {"field": 4},
                        {"field": 65535},
                        {"field": 65535},
                    ],
                    "another": [{"field": 1}, None],
                },
            }
        },
        "7d54fe08dd340f1c1c1a00000000ffff0800ffffffff205800000400ffffffff0200000001010000",
    ),
    (
        "ix",
        "primitive_types",
        {
            "bool": False,
            "i8": 127,
            "i16": -29741,
            "i32": 120729125,
            "i64": 9223372036854775807,
            "i128": -170141183460469231731687303715884105728,
            "u8": 4,
            "u16": 33970,
            "u32": 0,
            "u64": 18446744073709551615,
            "u128": 0,
            "f32": 669297.625,
            "f64": -760192738327.7247,
            "pubkey": PublicKey("UdxMjGRmWryHdUgB9dg9Qi93agQ5WYvSQmnfvgkytui"),
        },
        "0ee23aed31271ceb007fd38b252e3207ffffffffffffff7f0000000000000000000000000000008004b28400000000ffffffffffffffff000000000000000000000000000000001a67234931f78294e01f66c207147763700045c8716724b6923409c0a1980633915a607abe3996e37f99b32d",
    ),
    (
        "ix",
        "unsized_types",
        {"string": "héllo ✓", "bytes": b"2\xc1\xa2\\H\xa9\xc8"},
        "214a07e6bf8c66a50a00000068c3a96c6c6f20e29c930700000032c1a25c48a9c8",
    ),
    (
        "ix",
        "type_alias",
        {
            "alias_u8": 255,
            "alias_u8_array": b'\x89"\x0eo\xb3\x80\x8e\xfc',
            "alias_struct": {"u8": 0, "u16": 33008, "u32": 2152474070, "u64": 0},
            "alias_vec_string": ["abcabcabc", "abcabcabcabc"],
            "alias_option_vec_pubkey": [
                PublicKey("6AHwKEKnXuNMkt8CBbJ2cabzZNRYceBL41Lzedk3kcbm"),
                PublicKey("AqM6o23pLWV4FobT2s5jZg7kXoKo5bhMZej8KdZo33SB"),
                None,
            ],
            "alias_generic_const": [8, 4294967295, 1, 1],
            "alias_multiple_generics_mixed": [[False, False], [False, False]],
            "alias_external": 9223372036854775807,
        },
        "358411f979c23136ff89220e6fb3808efc00f080d6254c80000000000000000002000000090000006162636162636162630c00000061626361626361626361626303000000014cabcfe0b5106c807db3792156ae2588dbbfde26198704869935b3828dd7c90401921bc9c69d28e02eb73cca9b11b80101557daac6466f96cca77459261fea1e2c0008000000ffffffff01000000010000000200000000000000ffffffffffffff7f",
    ),
    (
        "acc",
        "GenericAccountCustomStruct",
        {
            "field": {
                "arr": [{"field": 4}, {"field": 44820}, {"field": 6910}, {"field": 7}],
                "sub_field": {
                    "sub_arr": [
                        {"field": 43741},
                        {"field": 3},
                        {"field": 65535},
                        {"field": 65535},
                        {"field": 0},
                        {"field": 0},
                        {"field": 0},
                        {"field": 65535},
                    ],
                    "another": [{"field": 8}, {"field": 0}, {"field": 0}],
                },
            }
        },
        "cc72b5a12d698e14040014affe1a0700ddaa0300ffffffff000000000000ffff03000000010800010000010000",
    ),
    (
        "acc",
        "EnumAccount",
        {"full_enum": {"Named": {"point_x": 0, "point_y": 8}}},
        "35dd2bbfe45ec9d00100000000000000000800000000000000",
    ),
]

CLMM_AMM_CONFIG = "daf42168cbcb2b6fff01000c429d170fffe416f1f46ec8574c7f790a055016bedc542271fc2a7678c0b2e9c0d40100c40900003c00409c000000000000dd89687a928976494bb4dee7c5caae9365536a89f681407d38e8f8c6a31d13c3000000000000000000000000000000000000000000000000"

CLMM_LOGS = [
    "Program 11111111111111111111111111111111 invoke [1]",
    "Program 11111111111111111111111111111111 success",
    "Program ComputeBudget111111111111111111111111111111 invoke [1]",
    "Program ComputeBudget111111111111111111111111111111 success",
    "Program ComputeBudget111111111111111111111111111111 invoke [1]",
    "Program ComputeBudget111111111111111111111111111111 success",
    "Program 5p5cohgrbHeP3nSRJ51nAinjsrPk4j4WUafeScvHW5KX invoke [1]",
    "Program CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK invoke [2]",
    "Program log: Instruction: SwapV2",
    "Program data: QMbN6CYIceLxeSYJn56zbmllI0/bCKEBs+uV5OfqdhiA5MbKqQDpt1I+UxxlTT8H73vwJfOyVVmkflxu0nyzZNfFYbHDrkuWSBsX99wpdPPzlFKI6z5nzxJaPIvHJbtabTYxYb07cMGQNl8XhjG6T2741ZP4xYuGFbAphMrXuLDX3xBweLixzb4BEUIAAAAAAAAAAAAAAAAA4fUFAAAAAAAAAAAAAAAAAB214sapNuJMAAAAAAAAAABLZu2XPQEAAAAAAAAAAAAABaL//wAAAAAAAAAAUMMAAAAAAAA=",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA invoke [3]",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA consumed 105 of 31923 compute units",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA success",
    "Program TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb invoke [3]",
    "Program log: Instruction: TransferChecked",
    "Program TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb consumed 3792 of 29501 compute units",
    "Program TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb success",
    "Program CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK consumed 50994 of 74435 compute units",
    "Program CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK success",
    "Program 5p5cohgrbHeP3nSRJ51nAinjsrPk4j4WUafeScvHW5KX consumed 54206 of 77550 compute units",
    "Program 5p5cohgrbHeP3nSRJ51nAinjsrPk4j4WUafeScvHW5KX success",
    "Program 11111111111111111111111111111111 invoke [1]",
    "Program 11111111111111111111111111111111 success",
]

DAMM_SWAP = [
    "swap2",
    "414b3f4ceb5b5b88f090be5493090000bea9fbbd0000000002",
    [
        "HLnpSz9h2S4hiLQ43rnSD9XkcUThA7B8hQMKmDaiTLcC",
        "3vb1qntfXyeNXSWnuvc57LoiUGuSZSJT3ivioEQ4Voj7",
        "BwDzo1HEsnjcdagoXccSUM97UWXCsRgV36ejEJNG6new",
        "5NNe7zov1WiU7UR8zvL4i79sAynpmSeNB9dgvKGsczZg",
        "725Vwdf6JfejqZzVSYsSvEEgr2Sh5QWnqtiiHnYn98Ky",
        "B45RbVap1c72C1WiR9UJTQ5kepo245eZsu1TTcjcwfy1",
        "So11111111111111111111111111111111111111112",
        "CePbmpP6vmCinmVsTZr4bEtarbV7KAzbEoMqzkrtE8DW",
        "4ibxgynVKmdeckgtJdice6EkuwJYsQT4segTViFr4iGq",
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
        "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",
        "3rmHSu74h1ZcmAisVcWerTCiRDQbUrBKmcwptYGjHfet",
        "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",
    ],
]

DAMM_EVENT = "e445a52e51cb9a1dbd4233a8265075992b719df75feed0942419547a4b24886ec3c6ed61eec62bfaeecec8555ec54e32000100f090be5493090000bea9fbbd00000000023c1f02b9000000003c1f02b9000000000000000000000000f090be5493090000db51407fa57253df3900000000000000de5135320000000077548d0c00000000000000000000000000000000000000003c1f02b900000000f090be5493090000f090be54930900000ba7306b000000009fc172e538000000b82127a65de80200"

PUMP_BUY = [
    "buy_exact_quote_in_v2",
    "c2ab1c46684d5b2f4928eb09000000009616e0a642000000",
    [
        "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf",
        "3r5cMYNqs4HxMC8XtuTnh6TxcCEMgiREtLF2GQ8mpump",
        "So11111111111111111111111111111111111111112",
        "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
        "BWNNnhN6id5j71h5wfkzmXjnV2fgF9zA61FqGJJjnakw",
        "4YyNFieNWSmSgWYwzs6bKoHbpWvDuUY8nUqsVoAaxviU",
        "5eHhjP8JaYkz83CWwvGU2uMUXefd3AazWGx4gpcuEEYD",
        "CASRL2zkwDnppxEFQ4LgdwgR9pdz5Q8R8nEMKVZ9QoLp",
        "CC9huPEfU5NRf1onHWNxbepcXfzoXKraUeEcLf56KgjJ",
        "5g5dqRJebeUpkm3WqxCjv1rJa5MzVSXiKko6UNkzQuCp",
        "416biw2nJY7L5w3wDp8MpthpKhTi3iazjwFYTQjDm7CJ",
        "2SQarCLrLGA73Hwqfo5fegUbzff88uFMnEq8Y5jP65Yf",
        "6SbPSbzYvsxUP4giR3V8q2nfJ75oW95wy5PVAAa1p9Ry",
        "BPxuKnoVQLzicS4R7KQ5kLpTf3rf18e5kwK3toaKiUkk",
        "9uReX6rX5LSTTz82poXZrr9HEwgXqxKUU4C8r4tELAzX",
        "D3dRWy5us8otDtqPSKxEtLnvc5HAiYGWSXczagzpdjqm",
        "7bBZQJJaqa9SjJRbUzoFxC7zYfw4AU7U53amzEZ59shZ",
        "Hq2wp8uJ9jCPsYgNHex8RtqdvMPfVGoYwjvF1ATiwn2Y",
        "EHr7SVdPzw3pWrWL5Ac6pgxUgdRKTk1ApaGzU9bNkp9S",
        "DoVFYTB4AhtjGdyq6VwjoY8zuVJLVzA8goCHAffhc15o",
        "8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt",
        "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        "11111111111111111111111111111111",
        "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1",
        "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
    ],
]

MARINADE_UNSTAKE = [
    "liquid_unstake",
    "1e1e77f0bfe30c108c0e000000000000",
    [
        "8szGkuLTAux9XMgZ2vtY39jVSowEcpBfFfD8hXSEqdGC",
        "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
        "UefNb6z6yvArqe4cJHTXCqStRsKmWhGxnZzuHbikP5Q",
        "7GgPYjS5Dza89wV6FpZ23kUJRG5vbQ1GM25ezspYFSoE",
        "B1aLzaNMeFVAyQ6f3XbbUyKcH2YPHu2fqiEagmiF23VR",
        "CnHZxcDk2zG6ou8nbaJkNTaRMCDGVa7nEsghpdedqSbM",
        "C5HishBuS8DTrPZgHUsZr3YJnWewHmBSqx1zd9oKs57p",
        "C5HishBuS8DTrPZgHUsZr3YJnWewHmBSqx1zd9oKs57p",
        "11111111111111111111111111111111",
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    ],
]

MARINADE_LOGS = [
    "Program MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD invoke [1]",
    "Program log: Instruction: LiquidUnstake",
    "Program log: msol_fee 42",
    "Program 11111111111111111111111111111111 invoke [2]",
    "Program 11111111111111111111111111111111 success",
    "Program log: treasury_msol_cut 21",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA invoke [2]",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA consumed 76 of 177673 compute units",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA success",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA invoke [2]",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA consumed 76 of 174836 compute units",
    "Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA success",
    "Program data: rQWTDwUOwnR1EZsxdYB1huP0p+XND4kOlqdTsQ/Mx2gelHOgCDJw8aSJyXmx4xEMazfOJdsKbf3Ypm/zUYJjWNjYv84sp3DLm7oQvsgAAADptru74QMAAAHXkWGNPQEAACkhAAAAAAAA8kkPAAAAAACMDgAAAAAAACoAAAAAAAAAFQAAAAAAAACEFAAAAAAAAAC4QeguAwAAlgAAAAMAAACIEwAA",
    "Program MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD consumed 30447 of 200000 compute units",
    "Program MarBmsSgKXdrN1egZf5sqe1TMai9K1rChYNDJgjq7aD success",
]

SQUADS_PROPOSAL = "1a5ebdbb74883521e39a170932c10984e6f55ef378b35ee70fac49d3d3db4924713eb7db833b03414706000000000000014daf2f6b00000000ff010000007a01edb98a4c5fcd2f6f0b6884de0f9873ef922152bc11f7a304657e615bbc91000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"

DAMM_POOL = "f19a6d0411b16dbc8033023b00000000010000000000b4000100000000000000d60000000000000000000000000000001400140000001027010000000000000060a4dc007907000001000a00780088133aa6306b00000000cb10c7bab88d06000000000000000000b6e2763e436cac100000000000000000a07f170000000000000000000000000000000000000000000000000000000000b2890e9f93347e0600000000000000001607307deaf5a5e7f46ff208f3816242f2e99346c99a9b95dd2546f0f119e7466781ec415545b9d06ca988ff7280c37e4d546d87864787af478761ebb68cad7f3eb34141b1096b4f978d1dbb7bd39d6641021d8e3878686980ceed825bff289934146aeead04ff19ca2da5ef54405e18369f901efe5f922555e80b988f8c61250000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000907baacbdca54c1a731f758f0c00000000000000000000000000000000000000000000000000001c333a20080000000000000000000000000000000000000000000000000000000000000000000000ffffffffffffffffffffffffffffffffe4e847e767b4cd10000000000000000001d9f36a000000000100010102000100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000a8c7f7ec21000000000000000000000000000000000000001c333a20080000000000000000000000000000000000000001000000000000000000000000000000c6ca81460368503e6b7153d7d5986834ac647e74e784f863f81beec5c3795b9de05d48ab08dc000061e97cb0f20000000100000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"

USDC_MINT = "0100000098fe86e88d9be2ea8bc1cca4878b2988c240f52b8424bfb40ed1a2ddcb5e199bfdff0c9c939d1b000601010000006270aa8a59c59405b45286c86772e6cd126e9b8a5d3a38536d37f7b414e8b667"

DRIFT_METADATA_ACCOUNT = "020954dbbe9ec960c98a7a293fe21336966fe180d151ae4b8179561f89854a53f60000000000000000000000000000000000000000000000000000000000000000010169646c0000000000000000000000000001020100e00500000000000000789ced5a4953db4814bef32bba7c99992a42599b97b9b10c300ca29c0402612ae5b4a5b6ad602dee6ed9d829fefb74b76cab653d2f4048e6602ed8afdfd64f6ffb04dff710aa60dfa784b1ca9fa8e27f08ba7c727e6835dddbbf022b6ce234f21c77fae1d4b8f89c1eb14e54fbd4f222cbba39afec4bd99070ec638e85f077f15d50221c12a58a0a558a49104784b2208e24bd7a601c98733a4b883727562b82f6a4b40611e334f5b810916efdab9833fd9a8571c0fb3ec5e37697c6615bc8a414471e6977d3c89f1910dc7eece53a14e584e22042bc4f50371d0c50070fa4188abb8ab6d0f34eea41239c0e38eac6147d0d317d205c18f2c9e357c4e3850da1534af631f5bdd827feb20e4abc58446082c6783020fc37863063b117602e7879fc4022843d2f4e237e5099a9fc92fb1f308f066110611ed3c245acdcbed3c83fdbd5fcb36939da17bbae9f682275edc030eb251f66de15e3f87df1497b2638e5fd98067ca205077a088a7a98314f890888085382274c455a0673fe70f1e000b929e3a8435031c89e0c265d44ace0b1523f167ee0ce40fa25b28914ce58d08b08854eb46a4868727e11a677d1d0c7d3a6c98f3ef963360c8793feb075990e9d7f42cbc1cefb5b2fb6722f9ef6d7474825d436d1b916b7554504a6e40192e78c109f212f96f522929aa3848a4c632252014381fc4d0aa684da1e89d2209aab5e99debf2b15425d8fe210311176a156c988f40dfc3f5e18f7c4cf5b45fe30e42d4a01404b6c8af541b827a3a8aebc7435c530c2839400bae48f5175ca12826c5461f20aee3a4cb6217273053368b1d90499ab06c80c7b57359fe5347cf32aecde8a78349e7371985c05751846ad44fdb244795a165c933498f6a0944930efcb63bd002acb660adf7527f2934d952f7af852e15332c0c521b738cada845e635bdb5155da9e75b82d1a8d681d11eb128a16cd7b1f2969d16a02acbaaeae12b54e0eb3c6b3a607685df4e2f8ead83dbd8b1dd7198e6f5a3df386a7465afb7c9b586e67d27b1c1eb123727777d1a5e3edbba84f1897235104af1d8f4b17d5ccdb17ae3362f159ebc175ef8fef53e61ed7e8f5d57d12dac9e9981cb5de77addae8ba31b96f3cbeccbe5c7f7e7a039c8de475f95c8ed16b6a67b33db5c9b46723e38d6da95a5a5fa34b736feed772f0370e953523c5b08146693840bfb680be67d8569958073aa1550384218da60d98361a00670d6204cc400a4de8d23630770ce07e86055906684dc80a30200d07b0624243c9748001065ddab080cb00e31dbeb409fa039831a1eb9816246e03d769349748c5d1a857c3f6336a450d6f12cbf14cbba86155573ebc966c67ad51c73ffbf4488d8ed91fdd775830bc751e6fcf4d8774afafd8e5c561e321badcde0d36619c841b8d1b1b7e3483b34f1a14a2bd2d6050bbb04b14fce09344b1a4460db0b3a75d7303e06549cc67765e8e76a59277999275507709485472142615bc15c0352dad40f40a32f505d5d0db634397d0ebcbd0bb965d7eac3b84fb2b116e290d77f0f605f07615605d010941586940936a35da0411eb2aec072264a3ba0212fe00f776d0b4ecca0e9afe6fa069e3dbb7faf4a2e753a77312f95e9d8cdcba7dea9e8da797add0b753fbfde3d5f434308e5c1ceca0e96beceda06946dc41d3858f3b683af767074d77d054b1fc08682a9bfa88b4593c58074a3f8e0949d4f8cef8d10087494c39437d32f05167028ff60c88e6084987a433454b50f4007d48a30c2f0c30e3fb0877b95096615226bd6072a3908838e0027045ba4a617f946132697c8e9c85135342e3e721597d9b35aa5ac1165a60e10f540dfdefb8ba484317b71ae53c782d96fd75d0f1b9fba17c1122528692d7af85eb36a3b75e196745a36d45db6f6d6fbe4ffec4ce35eb317bb3b30aa134a6c07f80c8e217d45a357f0fb470f726c2f3972eda7f8184ac270f8fd51b15f9ea208ab9ca939c597b21831ec8a402f6bbdcb251b2fc7724d6b1c0ff58ccdeb9e94242fa31c95c0831f7fa4baf7db2a56e83797395f9132089e63e686748addd3fc011abe4882b166037604a63c905790859cdded4e4bbb34a82bda7ff00870b005d"


def key(byte: int) -> PublicKey:
    return PublicKey(bytes([byte]) * 32)


def make_idl(**parts) -> dict:
    """A minimal IDL in the 0.30+ format."""
    return {
        "address": PROGRAM_ID,
        "metadata": {"name": "demo", "version": "0.1.0", "spec": "0.1.0"},
        "instructions": [],
        **parts,
    }


def struct_type(name: str, fields: list, **extra) -> dict:
    return {"name": name, "type": {"kind": "struct", "fields": fields}, **extra}


def one_arg_program(ty, types=()) -> Program:
    """A program with one instruction, ``run(value: ty)``."""
    run = {
        "name": "run",
        "discriminator": [1],
        "accounts": [],
        "args": [{"name": "value", "type": ty}],
    }
    return Program(make_idl(instructions=[run], types=list(types)))


def encode(ty, value, types=()) -> bytes:
    return one_arg_program(ty, types).instruction("run", {"value": value}).data[1:]


def roundtrip(ty, value, types=()):
    program = one_arg_program(ty, types)
    data = program.instruction("run", {"value": value}).data
    return program.decode_instruction(data).args["value"]


COUNTER_IDL = make_idl(
    instructions=[
        {
            "name": "increment",
            "discriminator": [11, 18, 104, 9, 104, 174, 59, 33],
            "accounts": [
                {"name": "counter", "writable": True},
                {"name": "authority", "signer": True},
                {"name": "referrer", "writable": True, "optional": True},
                {"name": "system_program", "address": "1" * 32},
            ],
            "args": [
                {"name": "amount", "type": "u64"},
                {"name": "memo_text", "type": {"option": "string"}},
            ],
        }
    ],
    accounts=[
        {"name": "Counter", "discriminator": [255, 176, 4, 245, 188, 253, 124, 25]}
    ],
    events=[{"name": "Incremented", "discriminator": [1, 2, 3, 4, 5, 6, 7, 8]}],
    errors=[
        {"code": 6000, "name": "Unauthorized", "msg": "You are not the owner"},
        {"code": 6001, "name": "Overflow"},
    ],
    types=[
        struct_type(
            "Counter",
            [{"name": "authority", "type": "pubkey"}, {"name": "count", "type": "u64"}],
        ),
        struct_type("Incremented", [{"name": "count", "type": "u64"}]),
    ],
)


# Reference vectors ----------------------------------------------------------


@pytest.mark.parametrize(
    ("idl", "program_id", "vector"),
    [(SQUADS_IDL, SQUADS_ID, vector) for vector in ANCHORPY_VECTORS]
    + [(ANCHOR_TEST_IDL, None, vector) for vector in TYPESCRIPT_VECTORS],
    ids=lambda value: value[1] if isinstance(value, tuple) else "",
)
def test_reference_vectors(idl, program_id, vector):
    kind, name, value, expected = vector
    program = Program(idl, program_id)
    data = bytes.fromhex(expected)
    if kind == "acc":
        assert program.encode_account(name, value) == data
        assert program.decode_account(name, data) == value
        assert program.decode_account_any(data) == (name, value)
    else:
        assert program.decode_instruction(data) == (name, value)
        fields = program._instructions[name]["args"]
        writer = solathon.anchor.BorshWriter()
        program._coder.fields(fields).encode(writer, value)
        assert data[8:] == writer.to_bytes()


# Mainnet data ---------------------------------------------------------------


def test_mainnet_account_from_program_metadata_idl():
    program = Program(CLMM_IDL)
    data = bytes.fromhex(CLMM_AMM_CONFIG)
    config = program.decode_account("AmmConfig", data)
    assert config["trade_fee_rate"] == 2500
    assert config["tick_spacing"] == 60
    assert config["owner"] == PublicKey("projjosVCPQH49d5em7VYS7fJZzaqKixqKtus7yk416")
    assert program.account_size("AmmConfig") == len(data) == 117


def test_mainnet_events_skip_other_programs():
    program = Program(CLMM_IDL)
    events = program.decode_events(CLMM_LOGS)
    assert [event.name for event in events] == ["SwapEvent"]
    assert events[0].data["pool_state"] == PublicKey(
        "HFcQBCMvHhifEX5UPtPFpc5e6K5yz9dgC67fKCNzNupA"
    )
    program.program_id = key(1)
    assert program.decode_events(CLMM_LOGS) == []


def test_mainnet_zero_copy_account():
    program = Program(DAMM_IDL)
    data = bytes.fromhex(DAMM_POOL)
    pool = program.decode_account("Pool", data)
    assert program.account_size("Pool") == len(data) == 1112
    assert program.encode_account("Pool", pool) == data
    assert pool["pool_fees"]["protocol_fee_percent"] == 20
    assert pool["sqrt_min_price"] <= pool["sqrt_price"] <= pool["sqrt_max_price"]


def test_mainnet_instruction_and_cpi_event():
    program = Program(DAMM_IDL)
    name, data, accounts = DAMM_SWAP
    decoded = program.decode_instruction(bytes.fromhex(data))
    assert decoded.name == name
    names = [item["name"] for item in DAMM_IDL["instructions"][0]["accounts"]]
    given = dict(zip(names, accounts, strict=True))
    del given["program"], given["pool_authority"]
    ix = program.instruction(name, decoded.args, given)
    assert ix.data.hex() == data
    assert [str(meta.public_key) for meta in ix.keys] == accounts

    event = program.decode_event(bytes.fromhex(DAMM_EVENT))
    assert event.name == "EvtSwap2"
    assert str(event.data["pool"]) in accounts


def test_mainnet_pdas_are_derived():
    """Rebuild a real pump.fun buy: 13 of its 27 accounts are PDAs we can derive."""
    program = Program(PUMP_IDL)
    name, data, accounts = PUMP_BUY
    items = PUMP_IDL["instructions"][0]["accounts"]
    given = {
        item["name"]: address
        for item, address in zip(items, accounts, strict=True)
        if "address" not in item and "pda" not in item and item["name"] != "program"
    }
    args = program.decode_instruction(bytes.fromhex(data)).args
    with pytest.raises(ValueError, match="creator_vault .*'bonding_curve.creator' is"):
        program.instruction(name, args, given)

    names = [item["name"] for item in items]
    given["creator_vault"] = accounts[names.index("creator_vault")]
    ix = program.instruction(name, args, given)
    assert ix.data.hex() == data
    assert [str(meta.public_key) for meta in ix.keys] == accounts


def test_mainnet_legacy_program():
    program = Program(MARINADE_IDL, MARINADE_ID)
    name, data, accounts = MARINADE_UNSTAKE
    names = [
        solathon.anchor._snake(item["name"])
        for ix in MARINADE_IDL["instructions"]
        if ix["name"] == "liquidUnstake"
        for item in ix["accounts"]
    ]
    given = dict(zip(names, accounts, strict=True))
    del given["system_program"], given["token_program"]
    decoded = program.decode_instruction(bytes.fromhex(data))
    ix = program.instruction("liquidUnstake", decoded.args, given)
    assert decoded.name == name == "liquid_unstake"
    assert ix.data.hex() == data
    assert [str(meta.public_key) for meta in ix.keys] == accounts

    (event,) = program.decode_events(MARINADE_LOGS)
    assert event.name == "LiquidUnstakeEvent"
    assert str(event.data["state"]) == accounts[0]


def test_mainnet_legacy_account_with_enum():
    program = Program(SQUADS_IDL, SQUADS_ID)
    name, proposal = program.decode_account_any(bytes.fromhex(SQUADS_PROPOSAL))
    assert name == "Proposal"
    assert proposal["status"] == {"Active": {"timestamp": 1798287181}}
    assert proposal["approved"] == [
        PublicKey("9DGSoK6azh5Sp2zKJdi1KcWBjCgLyBc54NLiU8RxDU1v")
    ]


def test_mainnet_coption_account():
    fields = [
        {"name": "mint_authority", "type": {"coption": "pubkey"}},
        {"name": "supply", "type": "u64"},
        {"name": "decimals", "type": "u8"},
        {"name": "is_initialized", "type": "bool"},
        {"name": "freeze_authority", "type": {"coption": "pubkey"}},
    ]
    program = Program(
        make_idl(
            accounts=[{"name": "Mint", "discriminator": []}],
            types=[struct_type("Mint", fields)],
        )
    )
    data = bytes.fromhex(USDC_MINT)
    mint = program.decode_account("Mint", data)
    assert mint["decimals"] == 6
    assert str(mint["mint_authority"]) == "BJE5MMbqXjVwjAF7oxwPYXnTXDyspzZyt4vwenNw5ruG"
    assert program.account_size("Mint") == len(data) == 82
    without = {**mint, "mint_authority": None}
    encoded = program.encode_account("Mint", without)
    assert encoded == bytes(36) + data[36:]
    assert program.decode_account("Mint", encoded) == without
    with pytest.raises(ValueError, match="No account type"):
        program.decode_account_any(data)
    with pytest.raises(ValueError, match="no discriminator"):
        program.account_filter("Mint")


# Account resolution ---------------------------------------------------------


@pytest.mark.parametrize(
    ("referrer", "expected"), [(None, PDA_EXPECTED[0]), (key(7), PDA_EXPECTED[1])]
)
def test_account_resolution_matches_typescript(referrer, expected):
    ix = Program(PDA_IDL).instruction(
        "openVault",
        {
            "vaultId": 72623859790382856,
            "params": {
                "label": "main",
                "delta": 513,
                "tag": [1, 2, 3, 4],
                "key": key(9),
            },
            "wide": 2**128 - 1,
            "raw": b"abc",
        },
        {
            "owner": key(1),
            "mint": key(2),
            "otherProgram": key(3),
            "referrer": referrer,
            "group": {"owner": key(4), "inner": {"mint": key(5)}},
        },
    )
    assert ix.data.hex() == expected["data"]
    assert [
        [str(meta.public_key), meta.is_signer, meta.is_writable] for meta in ix.keys
    ] == expected["keys"]


def test_given_address_wins_and_remaining_accounts_are_appended():
    extra = AccountMeta(key(9), is_signer=False, is_writable=True)
    ix = Program(COUNTER_IDL).instruction(
        "increment",
        {"amount": 1},
        {"counter": str(key(1)), "authority": key(2), "system_program": key(3)},
        [extra],
    )
    assert [meta.public_key for meta in ix.keys] == [
        key(1),
        key(2),
        PublicKey(PROGRAM_ID),  # The omitted optional account.
        key(3),
        key(9),
    ]
    assert [(meta.is_signer, meta.is_writable) for meta in ix.keys] == [
        (False, True),
        (True, False),
        (False, False),
        (False, False),
        (False, True),
    ]


def test_missing_nested_accounts_are_named_with_their_group():
    with pytest.raises(ValueError) as error:
        Program(PDA_IDL).instruction(
            "open_vault",
            {
                "vault_id": 1,
                "params": {
                    "label": "x" * 33,
                    "delta": 1,
                    "tag": bytes(4),
                    "key": key(9),
                },
                "wide": 1,
                "raw": b"",
            },
            {"owner": key(1), "mint": key(2)},
        )
    message = str(error.value)
    assert "other_program, group.owner, group.record" in message
    assert "it needs account 'other_program'" in message
    assert "Seed length cannot exceed 32 bytes" in message
    assert "group.inner.mint" in message
    assert 'Pass "group.name" as {"group": {"name": key}}' in message


# Types ----------------------------------------------------------------------

GENERIC_TYPES = [
    {
        "name": "Pair",
        "generics": [
            {"kind": "type", "name": "A"},
            {"kind": "type", "name": "B"},
            {"kind": "const", "name": "N", "type": "usize"},
        ],
        "type": {
            "kind": "struct",
            "fields": [
                {"name": "first", "type": {"generic": "A"}},
                {
                    "name": "rest",
                    "type": {"array": [{"generic": "B"}, {"generic": "N"}]},
                },
                {
                    "name": "inner",
                    "type": {
                        "defined": {
                            "name": "Choice",
                            # Anchor writes a const passed through as a "type" generic.
                            "generics": [
                                {"kind": "type", "type": {"vec": {"generic": "B"}}},
                                {"kind": "type", "type": {"generic": "N"}},
                            ],
                        }
                    },
                },
            ],
        },
    },
    {
        "name": "Choice",
        "generics": [
            {"kind": "type", "name": "T"},
            {"kind": "const", "name": "M", "type": "usize"},
        ],
        "type": {
            "kind": "enum",
            "variants": [
                {"name": "None"},
                {"name": "One", "fields": [{"generic": "T"}]},
                {
                    "name": "Many",
                    "fields": [
                        {"name": "raw", "type": {"array": ["u8", {"generic": "M"}]}}
                    ],
                },
            ],
        },
    },
]


def test_generics():
    ty = {
        "defined": {
            "name": "Pair",
            "generics": [
                {"kind": "type", "type": "u8"},
                {"kind": "type", "type": "u16"},
                {"kind": "const", "value": "2"},
            ],
        }
    }
    cases = [
        ({"One": [[5, 6]]}, "0102000300010200000005000600"),
        ({"Many": {"raw": b"\x07\x08"}}, "0102000300020708"),
        ("None", "010200030000"),
    ]
    for inner, expected in cases:
        value = {"first": 1, "rest": [2, 3], "inner": inner}
        assert encode(ty, value, GENERIC_TYPES).hex() == expected
        assert roundtrip(ty, value, GENERIC_TYPES) == value
    with pytest.raises(ValueError, match="takes 3 generic arguments, got 0"):
        encode({"defined": {"name": "Pair"}}, {}, GENERIC_TYPES)


def test_recursive_types_aliases_and_wide_integers():
    types = [
        struct_type(
            "Tree",
            [
                {"name": "value", "type": {"defined": {"name": "Amount"}}},
                {"name": "children", "type": {"vec": {"defined": {"name": "Tree"}}}},
            ],
        ),
        {"name": "Amount", "type": {"kind": "type", "alias": "i256"}},
    ]
    tree = {"value": -1, "children": [{"value": 2**255 - 1, "children": []}]}
    ty = {"defined": {"name": "Tree"}}
    assert encode(ty, tree, types) == (
        b"\xff" * 32 + struct.pack("<I", 1) + b"\xff" * 31 + b"\x7f" + bytes(4)
    )
    assert roundtrip(ty, tree, types) == tree
    assert roundtrip("u256", 2**256 - 1) == 2**256 - 1

    endless = one_arg_program({"option": ty}, types)
    link = bytes(32) + struct.pack("<I", 1)
    with pytest.raises(ValueError, match="nested too deeply"):
        endless.decode_instruction(b"\x01\x01" + link * 5000)


def test_zero_copy_layout_has_c_padding():
    inner = struct_type(
        "Inner",
        [{"name": "a", "type": "u32"}, {"name": "b", "type": "u8"}],
        serialization="bytemuckunsafe",
        repr={"kind": "c"},
    )
    outer = struct_type(
        "Outer",
        [
            {"name": "flag", "type": "bool"},
            {"name": "wide", "type": "u128"},
            {"name": "small", "type": "u16"},
            {"name": "items", "type": {"array": [{"defined": {"name": "Inner"}}, 2]}},
            {"name": "ratio", "type": "f64"},
        ],
        serialization="bytemuckunsafe",
        repr={"kind": "c"},
    )
    accounts = [{"name": "Outer", "discriminator": [9] * 8}]
    program = Program(make_idl(accounts=accounts, types=[outer, inner]))
    body = struct.pack("<?7xQQH2xIB3xIB3x4xd", True, 5, 0, 6, 1, 2, 3, 4, 0.5)
    value = {
        "flag": True,
        "wide": 5,
        "small": 6,
        "items": [{"a": 1, "b": 2}, {"a": 3, "b": 4}],
        "ratio": 0.5,
    }
    assert program.account_size("Outer") == 8 + len(body)
    assert program.decode_account("Outer", b"\x09" * 8 + body) == value
    assert program.encode_account("Outer", value) == b"\x09" * 8 + body

    packed = {**outer, "repr": {"kind": "c", "packed": True}}
    program = Program(make_idl(accounts=accounts, types=[packed, inner]))
    assert program.account_size("Outer") == 8 + 1 + 16 + 2 + 2 * 8 + 8

    unknown = {**outer, "repr": {"kind": "rust"}}
    program = Program(make_idl(accounts=accounts, types=[unknown, inner]))
    with pytest.raises(NotImplementedError, match="account 'Outer'.*not repr"):
        program.decode_account("Outer", b"\x09" * 8 + body)


def test_unsupported_types_are_reported():
    custom = struct_type("Odd", [], serialization={"custom": "wincode"})
    with pytest.raises(NotImplementedError, match="custom serialization"):
        encode({"defined": {"name": "Odd"}}, {}, [custom])
    with pytest.raises(NotImplementedError, match="hashMap"):
        encode({"hashMap": ["u8", "u8"]}, {})


def test_repeated_field_names_do_not_lose_data():
    # Drift's published LPPool account has two fields named "padding".
    fields = [{"name": "padding", "type": "u8"}, {"name": "padding", "type": "u16"}]
    program = Program(
        {
            "name": "drift",
            "instructions": [],
            "accounts": [struct_type("Pool", fields)],
        },
        DRIFT_ID,
    )
    data = anchor_account_discriminator("Pool") + b"\x01\x02\x00"
    assert program.decode_account("Pool", data) == {"padding": 1, "padding_2": 2}


# Legacy IDLs ----------------------------------------------------------------


def test_legacy_idl_is_normalized():
    idl = {
        "version": "0.1.0",
        "name": "legacy",
        "metadata": {"address": PROGRAM_ID},
        "instructions": [
            {
                "name": "swapV2",
                "accounts": [
                    {"name": "userAuthority", "isMut": True, "isSigner": True},
                    {
                        "name": "poolState",
                        "isMut": True,
                        "isSigner": False,
                        "pda": {
                            "seeds": [
                                {"kind": "const", "type": "string", "value": "pool"},
                                {"kind": "arg", "type": "u16", "path": "poolIndex"},
                                {
                                    "kind": "account",
                                    "type": "publicKey",
                                    "path": "userAuthority",
                                },
                            ]
                        },
                    },
                    {
                        "name": "referrer",
                        "isMut": True,
                        "isSigner": False,
                        "isOptional": True,
                    },
                    {"name": "rent", "isMut": False, "isSigner": False},
                    {"name": "clock", "isMut": False, "isSigner": False},
                    {
                        "name": "associatedTokenProgram",
                        "isMut": False,
                        "isSigner": False,
                    },
                    {"name": "eventAuthority", "isMut": False, "isSigner": False},
                    {"name": "program", "isMut": False, "isSigner": False},
                ],
                "args": [
                    {"name": "poolIndex", "type": "u16"},
                    {"name": "route", "type": {"vec": {"defined": "RouteStep"}}},
                ],
            }
        ],
        "types": [
            struct_type("RouteStep", [{"name": "mintIn", "type": "publicKey"}]),
            struct_type("Swapped", [{"name": "unrelated", "type": "u8"}]),
        ],
        "events": [
            {
                "name": "Swapped",
                "fields": [{"name": "amountOut", "type": "u64", "index": False}],
            }
        ],
    }
    original = copy.deepcopy(idl)
    program = Program(idl)
    assert idl == original
    user = key(1)
    ix = program.instruction(
        "swap_v2",
        {"pool_index": 7, "route": [{"mint_in": key(3)}]},
        {"user_authority": user},
    )
    assert ix.program_id == PublicKey(PROGRAM_ID)
    assert ix.data == (
        anchor_instruction_discriminator("swap_v2")
        + b"\x07\x00\x01\x00\x00\x00"
        + bytes(key(3))
    )
    program_id = ix.program_id
    pool, _ = PublicKey.find_program_address(
        [b"pool", b"\x07\x00", bytes(user)], program_id
    )
    event_authority, _ = PublicKey.find_program_address(
        [b"__event_authority"], program_id
    )
    assert [str(meta.public_key) for meta in ix.keys] == [
        str(user),
        str(pool),
        PROGRAM_ID,
        "SysvarRent111111111111111111111111111111111",
        "SysvarC1ock11111111111111111111111111111111",
        "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
        str(event_authority),
        PROGRAM_ID,
    ]
    # The event and an unrelated type share the name "Swapped".
    data = anchor_event_discriminator("Swapped") + struct.pack("<Q", 5)
    assert program.decode_event(data) == Event("Swapped", {"amount_out": 5})


def test_shank_idl_uses_its_own_discriminants():
    idl = {
        "name": "token_metadata",
        "metadata": {"origin": "shank", "address": PROGRAM_ID},
        "instructions": [
            {
                "name": "BurnNft",
                "accounts": [{"name": "owner", "isMut": True, "isSigner": True}],
                "args": [],
                "discriminant": {"type": "u8", "value": 29},
            }
        ],
    }
    ix = Program(idl).instruction("burn_nft", accounts={"owner": key(1)})
    assert ix.data == b"\x1d"


# Loading --------------------------------------------------------------------


def test_program_accepts_dict_json_and_path(tmp_path):
    path = tmp_path / "counter.json"
    path.write_text(json.dumps(COUNTER_IDL))
    for source in (COUNTER_IDL, json.dumps(COUNTER_IDL), path, str(path)):
        program = Program(source)
        assert program.name == "demo"
        assert program.program_id == PublicKey(PROGRAM_ID)
    assert Program(COUNTER_IDL, SQUADS_ID).program_id == PublicKey(SQUADS_ID)
    assert repr(program) == f"Program(name='demo', program_id='{PROGRAM_ID}')"


def test_invalid_idls_are_rejected():
    with pytest.raises(ValueError, match="Pass it: Program"):
        Program(SQUADS_IDL | {"metadata": {}})
    with pytest.raises(ValueError, match="no 'instructions' list"):
        Program({"openapi": "3.0"})
    with pytest.raises(ValueError, match="Codama"):
        Program({"kind": "rootNode", "program": {}})
    broken = copy.deepcopy(COUNTER_IDL)
    del broken["instructions"][0]["discriminator"]
    with pytest.raises(ValueError, match="'increment' has no 'discriminator'"):
        Program(broken)


# Accounts and events --------------------------------------------------------


def test_account_helpers():
    program = Program(COUNTER_IDL)
    value = {"authority": key(1), "count": 5}
    data = program.encode_account("Counter", value)
    assert data.hex().startswith("ffb004f5bcfd7c19")
    assert program.decode_account("counter", data + bytes(50)) == value
    assert program.account_size("Counter") == 48
    assert program.account_filter("Counter") == {
        "memcmp": {"offset": 0, "bytes": "jmVQbGxuVYt"}
    }


def test_account_size_needs_fixed_size_fields():
    fields = [{"name": "label", "type": {"option": "string"}}]
    program = Program(
        make_idl(
            accounts=[{"name": "Note", "discriminator": [1] * 8}],
            types=[struct_type("Note", fields)],
        )
    )
    with pytest.raises(ValueError, match="'Note' has no fixed size.*\"string\""):
        program.account_size("Note")


def test_account_errors_explain_the_mismatch():
    program = Program(CLMM_IDL)
    data = bytes.fromhex(CLMM_AMM_CONFIG)
    with pytest.raises(ValueError, match="account 'AmmConfig': .*underflow"):
        program.decode_account("AmmConfig", data[:60])
    with pytest.raises(ValueError, match="Unknown account 'AmConfig'.*'AmmConfig'"):
        program.decode_account("AmConfig", data)
    with pytest.raises(ValueError, match="data starts with nothing"):
        program.decode_account("AmmConfig", b"")
    with pytest.raises(ValueError, match="No account type of program"):
        program.decode_account_any(bytes(64))


def test_truncated_data_only_raises_value_error():
    program = Program(DAMM_IDL)
    data = bytes.fromhex(DAMM_POOL)
    for end in range(8, len(data), 37):
        with pytest.raises(ValueError, match="Cannot decode account 'Pool'"):
            program.decode_account("Pool", data[:end])


def test_longest_discriminator_wins():
    event = [{"name": "count", "type": "u8"}]
    program = Program(
        make_idl(
            events=[
                {"name": "Short", "discriminator": [1]},
                {"name": "Long", "discriminator": [1, 2]},
            ],
            types=[struct_type("Short", event), struct_type("Long", event)],
        )
    )
    assert program.decode_event(b"\x01\x02\x03") == Event("Long", {"count": 3})
    assert program.decode_event(b"\x01\x03") == Event("Short", {"count": 3})


def test_events_are_attributed_to_the_running_program():
    program = Program(COUNTER_IDL)

    def line(count: int) -> str:
        raw = bytes(range(1, 9)) + struct.pack("<Q", count)
        return "Program data: " + base64.b64encode(raw).decode()

    logs = [
        f"Program {PROGRAM_ID} invoke [1]",
        line(1),
        f"Program {SQUADS_ID} invoke [2]",
        line(2),
        f"Program {SQUADS_ID} success",
        line(3),
        "Program data: not base64!",
        "Program data: AAAA",
        f"Program {PROGRAM_ID} success",
        f"Program {SQUADS_ID} invoke [1]",
        line(4),
        f"Program {SQUADS_ID} failed: custom program error: 0x1",
    ]
    counts = [event.data["count"] for event in program.decode_events(logs)]
    assert counts == [1, 3]
    assert program.decode_events([line(9)]) == [Event("Incremented", {"count": 9})]
    with pytest.raises(ValueError, match="list of log lines"):
        program.decode_events(line(1))
    with pytest.raises(ValueError, match="No event of program"):
        program.decode_event(bytes(16))


# Program errors -------------------------------------------------------------


def test_error_lookup():
    program = Program(COUNTER_IDL)
    assert program.error(6000) == (6000, "Unauthorized", "You are not the owner")
    assert program.error(6001) == (6001, "Overflow", "Overflow")
    assert program.error(2006).name == "ConstraintSeeds"
    assert program.error(3012).name == "AccountNotInitialized"
    assert program.error(7777) is None


def test_parse_error_sources():
    program = Program(COUNTER_IDL)
    failed = f"Program {PROGRAM_ID} failed: custom program error: 0x1770"
    simulation = {"err": {"InstructionError": [0, {"Custom": 6000}]}, "logs": [failed]}
    message = "Transaction simulation failed: custom program error: 0x1770"
    sources = [
        [failed],
        failed,
        simulation,
        simulation["err"],
        RPCRequestError(message),
        RPCRequestError("Simulation failed", data=simulation),
        RPCRequestError("RPC Error: {'InstructionError': [2, {'Custom': 6000}]}"),
    ]
    for source in sources:
        assert program.parse_error(source).name == "Unauthorized", source
    other = [
        f"Program {SQUADS_ID} failed: custom program error: 0x1770",
        failed,
    ]
    assert program.parse_error(other) is None
    assert program.parse_error(RPCRequestError("Blockhash not found")) is None


# Input errors ---------------------------------------------------------------

COUNTER_ACCOUNTS = {"counter": key(1), "authority": key(2)}


@pytest.mark.parametrize(
    ("name", "args", "accounts", "expected"),
    [
        (
            "incremnt",
            {},
            {},
            "Unknown instruction 'incremnt'. Did you mean 'increment'?",
        ),
        (
            "increment",
            {},
            COUNTER_ACCOUNTS,
            "missing required argument: amount. Expected",
        ),
        (
            "increment",
            {"amount": 1, "memo": "x"},
            COUNTER_ACCOUNTS,
            "unknown argument 'memo'. Did you mean 'memo_text'?",
        ),
        (
            "increment",
            {"amount": "1"},
            COUNTER_ACCOUNTS,
            "amount: expected u64 (int), got str '1'",
        ),
        ("increment", {"amount": True}, COUNTER_ACCOUNTS, "got bool True"),
        ("increment", {"amount": 2**64}, COUNTER_ACCOUNTS, "out of range for u64"),
        ("increment", {"amount": -1}, COUNTER_ACCOUNTS, "amount: -1 is out of range"),
        ("increment", [1], COUNTER_ACCOUNTS, "expected a dict with arguments amount"),
        (
            "increment",
            {"amount": 1},
            {},
            "missing required accounts: counter, authority. Expected accounts: "
            "counter, authority, referrer, system_program.",
        ),
        (
            "increment",
            {"amount": 1},
            {**COUNTER_ACCOUNTS, "authorty": key(1)},
            "unknown account 'authorty'. Did you mean 'authority'?",
        ),
        (
            "increment",
            {"amount": 1},
            {**COUNTER_ACCOUNTS, "counter": "nope"},
            "account counter: Invalid public key",
        ),
    ],
)
def test_instruction_errors(name, args, accounts, expected):
    with pytest.raises(ValueError) as error:
        Program(COUNTER_IDL).instruction(name, args, accounts)
    assert expected in str(error.value)


def test_nested_value_errors_show_the_path():
    program = Program(ANCHOR_TEST_IDL)
    accounts = {"account": key(1)}
    cases = [
        ({"Named": {"point_x": 1}}, "full_enum.Named: missing required field: point_y"),
        ({"Unnamed": [1, 2, 70000, 4]}, "full_enum.Unnamed[2]: 70000 is out of range"),
        ({"Unnamed": 5}, "expected a list of 4 items, got int 5"),
        ("Unti", "Unknown enum variant 'Unti'. Did you mean 'Unit'?"),
        ({"Unit": {"x": 1}}, "enum variant 'Unit' takes no fields"),
        (7, "expected an enum value"),
    ]
    for value, expected in cases:
        with pytest.raises(ValueError) as error:
            program.instruction("enm", {"full_enum": value}, accounts)
        assert expected in str(error.value)
    with pytest.raises(ValueError, match="expected exactly 4 bytes, got 3"):
        encode({"array": ["u8", 4]}, b"abc")
    with pytest.raises(ValueError, match="expected bytes or a list of ints"):
        encode("bytes", "text")


# Fetching -------------------------------------------------------------------


class FakeClient:
    """Serves accounts the way `Client` does, with or without ``clean_response``."""

    def __init__(self, accounts: dict[str, tuple[str, bytes]], clean: bool = True):
        self.accounts = accounts
        self.clean = clean

    def get_multiple_accounts(self, pubkeys, commitment=None):
        self.commitment = commitment
        value = []
        for pubkey in pubkeys:
            found = self.accounts.get(str(pubkey))
            value.append(
                found
                and {
                    "lamports": 1,
                    "owner": found[0],
                    "executable": False,
                    "rentEpoch": 0,
                    "data": [base64.b64encode(found[1]).decode(), "base64"],
                }
            )
        if self.clean:
            return [AccountInfo(item) if item else None for item in value]
        return {"jsonrpc": "2.0", "id": 1, "result": {"context": {}, "value": value}}


class FakeAsyncClient(FakeClient):
    async def get_multiple_accounts(self, pubkeys, commitment=None):
        return super().get_multiple_accounts(pubkeys, commitment)


# The addresses where mainnet stores these two IDLs.
DRIFT_METADATA_ADDRESS = "7DuBKBbixzCJEFgvAxpt7MCUuSwuY854iYJ4BLpzPEVt"
MARINADE_IDL_ADDRESS = "9jWC3EixD3D7ChMrrSRw3opnGHQ8YxZGJqGkzcup3tAn"


def legacy_idl_account(idl: dict) -> bytes:
    content = zlib.compress(json.dumps(idl).encode())
    header = bytes.fromhex("184662bf3a907b9e") + bytes(32)
    return header + struct.pack("<I", len(content)) + content + bytes(100)


@pytest.mark.parametrize("clean", [True, False])
def test_fetch_idl_from_program_metadata(clean):
    account = (str(PROGRAM_METADATA_PROGRAM_ID), bytes.fromhex(DRIFT_METADATA_ACCOUNT))
    client = FakeClient({DRIFT_METADATA_ADDRESS: account}, clean)
    program = Program.fetch(client, DRIFT_ID)
    assert program.name == "drift"
    assert list(program._instructions) == [
        ix["name"] for ix in fetch_idl(client, DRIFT_ID)["instructions"]
    ]


def test_fetch_legacy_idl_and_account():
    accounts = {MARINADE_IDL_ADDRESS: (MARINADE_ID, legacy_idl_account(MARINADE_IDL))}
    assert fetch_idl(FakeClient(accounts), MARINADE_ID) == MARINADE_IDL

    async def load():
        client = FakeAsyncClient(accounts)
        assert await fetch_idl_async(client, SQUADS_ID) is None
        return await Program.fetch_async(client, MARINADE_ID)

    assert asyncio.run(load()).program_id == PublicKey(MARINADE_ID)


def test_fetch_reports_missing_and_corrupt_idls():
    assert fetch_idl(FakeClient({}), DRIFT_ID) is None
    with pytest.raises(ValueError, match="has no IDL on chain"):
        Program.fetch(FakeClient({}), DRIFT_ID)

    def fetch_metadata(data: bytes):
        account = (str(PROGRAM_METADATA_PROGRAM_ID), data)
        return fetch_idl(FakeClient({DRIFT_METADATA_ADDRESS: account}), DRIFT_ID)

    good = bytes.fromhex(DRIFT_METADATA_ACCOUNT)
    with pytest.raises(ValueError, match="corrupt"):
        fetch_metadata(good[:96] + bytes(len(good) - 96))
    with pytest.raises(ValueError, match="cut short"):
        fetch_metadata(good[:200])
    with pytest.raises(ValueError, match="only points to b'https://x.y'"):
        fetch_metadata(good[:86] + b"\x01" + good[87:96] + b"https://x.y")
    with pytest.raises(ValueError, match="not UTF-8 JSON"):
        fetch_metadata(good[:85] + b"\x02" + good[86:])
    with pytest.raises(ValueError, match="not valid"):
        fetch_metadata(good[:1] + bytes(32) + good[33:])
    bomb = zlib.compress(bytes(17 * 1024 * 1024))
    size = struct.pack("<I", len(bomb))
    with pytest.raises(ValueError, match="larger than 16 MiB"):
        fetch_metadata(good[:87] + size + bytes(5) + bomb)


def test_fetch_account():
    program = Program(COUNTER_IDL)
    value = {"authority": key(1), "count": 5}
    data = program.encode_account("Counter", value)
    accounts = {str(key(1)): (PROGRAM_ID, data), str(key(2)): (SQUADS_ID, data)}
    client = FakeClient(accounts)
    assert program.fetch_account(client, "Counter", key(1)) == value
    # Reads at confirmed by default, so a freshly written account is visible.
    assert client.commitment == "confirmed"
    program.fetch_account(client, "Counter", key(1), commitment="finalized")
    assert client.commitment == "finalized"
    with pytest.raises(ValueError, match="is owned by SQDS4"):
        program.fetch_account(client, "Counter", key(2))
    with pytest.raises(ValueError, match="does not exist"):
        program.fetch_account(client, "Counter", key(3))
    fetched = program.fetch_account_async(FakeAsyncClient(accounts), "Counter", key(1))
    assert asyncio.run(fetched) == value


# Module ---------------------------------------------------------------------


def test_fixed_array_bounds_and_zero_width_protection():
    # Finding #2: zero-width fixed array elements and oversized lengths.
    p = one_arg_program({"array": [{"array": ["u8", 0]}, 500]})
    with pytest.raises(ValueError, match="zero-sized|zero"):
        p.decode_instruction(b"\x01")

    empty_struct = struct_type("Empty", [])
    with pytest.raises(ValueError, match="zero-sized|zero"):
        one_arg_program(
            {"array": [{"defined": {"name": "Empty"}}, 500]}, [empty_struct]
        ).decode_instruction(b"\x01")

    with pytest.raises(ValueError, match="zero-sized|zero"):
        one_arg_program(
            {"array": [{"array": [{"array": ["u8", 0]}, 5]}, 5]}
        ).decode_instruction(b"\x01")

    for bad_ty in (
        {"array": ["u8", 2**32 - 1]},
        {"array": [{"array": ["u8", 0]}, 2**32 - 1]},
        {"array": [{"array": ["u8", 100_000]}, 100_000]},
        {"array": ["u16", 1_500_000]},
        {"array": ["u8", True]},
        {"array": ["u8", -1]},
        {"array": ["u8", 1.5]},
        {"array": ["u8", "4"]},
    ):
        with pytest.raises(ValueError):
            one_arg_program(bad_ty).instruction("run", {"value": []})
        with pytest.raises(ValueError):
            one_arg_program(bad_ty).decode_instruction(b"\x01")
        with pytest.raises(ValueError):
            Program(
                make_idl(
                    accounts=[{"name": "Big", "discriminator": [1]}],
                    types=[struct_type("Big", [{"name": "a", "type": bad_ty}])],
                )
            ).account_size("Big")
        with pytest.raises(ValueError):
            Program(
                make_idl(
                    accounts=[{"name": "Big", "discriminator": [1]}],
                    types=[
                        struct_type(
                            "Big",
                            [{"name": "a", "type": bad_ty}],
                            serialization="bytemuckunsafe",
                            repr={"kind": "c"},
                        )
                    ],
                )
            ).decode_account("Big", b"\x01")

    # Small zero-width array (<= 16) still works.
    small_zero = one_arg_program({"array": [{"array": ["u8", 0]}, 4]})
    assert small_zero.decode_instruction(b"\x01").args["value"] == [b""] * 4

    # Recursive defined type inside fixed array does not hit RecursionError.
    tree_types = [
        struct_type(
            "Tree",
            [
                {"name": "value", "type": "u8"},
                {"name": "children", "type": {"vec": {"defined": {"name": "Tree"}}}},
            ],
        )
    ]
    forest = one_arg_program({"array": [{"defined": {"name": "Tree"}}, 2]}, tree_types)
    forest_val = [
        {"value": 1, "children": []},
        {"value": 2, "children": [{"value": 3, "children": []}]},
    ]
    encoded_forest = forest.instruction("run", {"value": forest_val}).data
    assert forest.decode_instruction(encoded_forest).args["value"] == forest_val


def test_account_privilege_flags_require_strict_bools_and_consistency():
    # Finding #5: malformed IDL flags must not coerce via bool().
    bad_accounts = [
        {"name": "a", "signer": "false", "writable": "false"},
        {"name": "a", "isMut": 1},
        {"name": "a", "isSigner": 0},
        {"name": "a", "optional": None},
        {"name": "a", "isOptional": "true"},
        {"name": "a", "writable": True, "isMut": False},
        {"name": "a", "signer": False, "isSigner": True},
        {"name": "a", "optional": True, "isOptional": False},
    ]
    for acc in bad_accounts:
        run = {"name": "run", "discriminator": [1], "accounts": [acc]}
        with pytest.raises(ValueError, match="bool|contradictory"):
            Program(make_idl(instructions=[run]))


def test_nested_option_roundtrip_preserves_some_none():
    # Finding #6: nested options use Some(...) so Some(None) != None.
    p = one_arg_program({"option": {"option": "u8"}})
    for raw, expected in (
        (b"\x00", None),
        (b"\x01\x00", Some(None)),
        (b"\x01\x01\x00", Some(0)),
        (b"\x01\x01\x2a", Some(42)),
    ):
        decoded = p.decode_instruction(b"\x01" + raw)
        assert decoded.args == {"value": expected}
        rebuilt = p.instruction("run", decoded.args)
        assert rebuilt.data == b"\x01" + raw

    # Reject bare value when Some(...) is required.
    with pytest.raises(ValueError, match="Some"):
        p.instruction("run", {"value": 5})

    # Three levels and alias resolving to option.
    alias_types = [
        {"name": "OptU8", "type": {"kind": "type", "alias": {"option": "u8"}}}
    ]
    p_alias = one_arg_program({"option": {"defined": {"name": "OptU8"}}}, alias_types)
    assert p_alias.decode_instruction(b"\x01\x01\x00").args == {"value": Some(None)}
    assert p_alias.instruction("run", {"value": Some(None)}).data == b"\x01\x01\x00"
    assert p_alias.instruction("run", {"value": None}).data == b"\x01\x00"

    p3 = one_arg_program({"option": {"option": {"option": "u8"}}})
    assert p3.decode_instruction(b"\x01\x01\x01\x00").args == {
        "value": Some(Some(None))
    }
    assert (
        p3.instruction("run", {"value": Some(Some(None))}).data == b"\x01\x01\x01\x00"
    )

    # COption wrapping an option.
    p_copt = Program(
        make_idl(
            accounts=[{"name": "C", "discriminator": [1]}],
            types=[
                struct_type("C", [{"name": "v", "type": {"coption": {"option": "u8"}}}])
            ],
        )
    )
    encoded_some_none = p_copt.encode_account("C", {"v": Some(None)})
    assert p_copt.decode_account("C", encoded_some_none) == {"v": Some(None)}
    encoded_none = p_copt.encode_account("C", {"v": None})
    assert p_copt.decode_account("C", encoded_none) == {"v": None}


def test_pda_vec_u8_arg_seed_and_unsupported_dict_seed():
    # Finding #11: {"vec": "u8"} PDA seed works without length prefix; other dicts raise ValueError.
    run = {
        "name": "run",
        "discriminator": [1],
        "args": [{"name": "v", "type": {"vec": "u8"}}],
        "accounts": [
            {
                "name": "vault",
                "pda": {"seeds": [{"kind": "arg", "path": "v"}]},
            }
        ],
    }
    ix = Program(make_idl(instructions=[run])).instruction("run", {"v": b"abc"})
    expected_pda, _ = PublicKey.find_program_address([b"abc"], PublicKey(PROGRAM_ID))
    assert ix.keys[0].public_key == expected_pda

    # Alias to {"vec": "u8"} also works.
    run_alias = {
        "name": "run",
        "discriminator": [1],
        "args": [{"name": "v", "type": {"defined": {"name": "RawBytes"}}}],
        "accounts": [
            {
                "name": "vault",
                "pda": {"seeds": [{"kind": "arg", "path": "v"}]},
            }
        ],
    }
    alias_type = {"name": "RawBytes", "type": {"kind": "type", "alias": {"vec": "u8"}}}
    ix_alias = Program(
        make_idl(instructions=[run_alias], types=[alias_type])
    ).instruction("run", {"v": b"abc"})
    assert ix_alias.keys[0].public_key == expected_pda

    # Unsupported dict seed type raises ValueError (not TypeError).
    bad_run = {
        "name": "run",
        "discriminator": [1],
        "args": [{"name": "v", "type": {"vec": "u16"}}],
        "accounts": [
            {
                "name": "vault",
                "pda": {"seeds": [{"kind": "arg", "path": "v"}]},
            }
        ],
    }
    with pytest.raises(ValueError, match="cannot be turned into a seed"):
        Program(make_idl(instructions=[bad_run])).instruction("run", {"v": [1, 2]})


def test_parse_error_ignores_program_log_spoofing():
    # Finding #15: Program log: / Program data: / Program return: must not forge failure attribution.
    program = Program(COUNTER_IDL)
    spoof_other = [
        f"Program log: Program {PROGRAM_ID} failed: custom program error: 0x1770",
        f"Program {SQUADS_ID} failed: custom program error: 0x1771",
    ]
    assert program.parse_error(spoof_other) is None

    spoof_only = [
        f"Program log: Program {PROGRAM_ID} failed: custom program error: 0x1770",
    ]
    assert program.parse_error(spoof_only) is None

    spoof_data = [
        f"Program data: Program {PROGRAM_ID} failed: custom program error: 0x1770",
        f"Program return: {SQUADS_ID} custom program error: 0x1770",
    ]
    assert program.parse_error(spoof_data) is None

    spoof_exc = RPCRequestError(
        f"Simulation failed\nProgram log: Program {PROGRAM_ID} failed: custom program error: 0x1770"
    )
    assert program.parse_error(spoof_exc) is None

    spoof_with_err = {
        "err": {"InstructionError": [0, {"Custom": 6000}]},
        "logs": [
            f"Program log: Program {PROGRAM_ID} failed: custom program error: 0x1770",
            f"Program {SQUADS_ID} failed: custom program error: 0x1771",
        ],
    }
    assert program.parse_error(spoof_with_err) is None


def test_malformed_idl_raises_contextual_value_error():
    # Finding #18: malformed IDL entries raise ValueError, not KeyError/IndexError/TypeError.
    malformed_cases = [
        make_idl(instructions=[{}]),
        make_idl(instructions=[{"name": "run"}]),
        make_idl(
            instructions=[{"name": "run", "discriminator": [1], "accounts": "bad"}]
        ),
        make_idl(
            instructions=[
                {
                    "name": "run",
                    "discriminator": [1],
                    "accounts": [{"name": "a", "pda": {}}],
                }
            ]
        ),
        make_idl(
            instructions=[
                {
                    "name": "run",
                    "discriminator": [1],
                    "accounts": [{"name": "a", "pda": {"seeds": [{}]}}],
                }
            ]
        ),
        make_idl(types=[struct_type("X", [{"name": "x", "type": {"array": []}}])]),
        make_idl(types=[struct_type("X", [{"name": "x", "type": {"defined": {}}}])]),
        make_idl(types=[{"name": "E", "type": {"kind": "enum", "variants": [{}]}}]),
        make_idl(types=[{"name": "A", "type": {"kind": "type"}}]),
        make_idl(accounts=[{}]),
        make_idl(events=[{}]),
        make_idl(
            instructions=[{"name": "run", "discriminator": [999], "accounts": []}]
        ),
        make_idl(
            instructions=[
                {
                    "name": "run",
                    "discriminator": [1],
                    "accounts": [],
                    "args": [{"name": "a", "type": None}],
                }
            ]
        ),
        make_idl(types=[struct_type("X", [{"name": "x"}])]),
        make_idl(types=[struct_type("X", "bad")]),
        make_idl(
            instructions=[
                {
                    "name": "run",
                    "discriminator": [1],
                    "accounts": [{"name": "a", "pda": {"seeds": [{"kind": "arg"}]}}],
                }
            ]
        ),
    ]
    for idl in malformed_cases:
        with pytest.raises(ValueError):
            Program(idl)
    with pytest.raises(ValueError):
        Program(123)  # type: ignore[arg-type]


def test_module_docstring_example_runs():
    finder = doctest.DocTestFinder(recurse=False)
    (example,) = finder.find(solathon.anchor, "solathon.anchor")
    assert doctest.DocTestRunner().run(example).failed == 0


def test_import_does_not_load_the_http_client():
    code = "import sys, solathon.anchor; sys.exit('httpx' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
