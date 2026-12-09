"""Unit tests for Solathon 3 pure-Python features: Borsh, ALT, Stake, Token-2022, HTTP retry, WebSockets."""

from __future__ import annotations

import base64
import json
import struct

import httpx
import pytest

from solathon import (
    Client,
    Keypair,
    PublicKey,
    Signature,
)
from solathon.borsh import (
    BorshReader,
    BorshWriter,
    anchor_account_discriminator,
    anchor_event_discriminator,
    anchor_instruction_discriminator,
)
from solathon.core.base58 import b58decode, b58encode_str
from solathon.core.instructions import NonceAccount, create_nonce_account
from solathon.core.types.account_info import AccountInfo
from solathon.programs import (
    ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
    STAKE_PROGRAM_ID,
    Authorized,
    Lockup,
    StakeAuthorize,
    authorize_stake,
    close_lookup_table,
    create_lookup_table,
    create_stake_account,
    deactivate_lookup_table,
    deactivate_stake,
    delegate_stake,
    derive_lookup_table_address,
    extend_lookup_table,
    freeze_lookup_table,
    merge_stake,
    split_stake,
    withdraw_stake,
)
from solathon.token import (
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    AuthorityType,
    TokenAccountState,
    TokenExtensionType,
    approve,
    approve_checked,
    burn,
    burn_checked,
    calculate_transfer_fee,
    close_account,
    disable_cpi_guard,
    disable_required_memo_transfers,
    enable_cpi_guard,
    enable_required_memo_transfers,
    freeze_account,
    get_account_len,
    get_mint_len,
    harvest_withheld_tokens_to_mint,
    initialize_account,
    initialize_account2,
    initialize_account3,
    initialize_default_account_state,
    initialize_immutable_owner,
    initialize_interest_bearing_mint,
    initialize_metadata_pointer,
    initialize_mint,
    initialize_mint2,
    initialize_mint_close_authority,
    initialize_multisig,
    initialize_non_transferable_mint,
    initialize_pausable_config,
    initialize_permanent_delegate,
    initialize_token_metadata,
    initialize_transfer_fee_config,
    initialize_transfer_hook,
    mint_to,
    mint_to_checked,
    parse_metadata_pointer,
    parse_token_metadata,
    parse_transfer_fee_config,
    pause_mint,
    recover_nested_associated_token_account,
    remove_token_metadata_key,
    resume_mint,
    revoke,
    set_authority,
    sync_native,
    thaw_account,
    transfer,
    transfer_checked_with_fee,
    update_default_account_state,
    update_interest_bearing_mint_rate,
    update_token_metadata_field,
    withdraw_withheld_tokens_from_accounts,
    withdraw_withheld_tokens_from_mint,
)
from solathon.ws_client import normalize_ws_endpoint


def _pk(n: int) -> PublicKey:
    return PublicKey(bytes([n % 256]) * 32)


def test_borsh_round_trip_all_primitives() -> None:
    pk = Keypair().public_key
    writer = BorshWriter()
    writer.write_bool(True)
    writer.write_u8(255)
    writer.write_i8(-128)
    writer.write_u16(65535)
    writer.write_i16(-32000)
    writer.write_u32(4_000_000_000)
    writer.write_i32(-2_000_000_000)
    writer.write_u64(2**64 - 1)
    writer.write_i64(-(2**62))
    writer.write_u128(2**120 + 7)
    writer.write_i128(-(2**120 + 7))
    writer.write_f32(1.5)
    writer.write_f64(3.141592653589793)
    writer.write_bytes(b"\xde\xad\xbe\xef")
    writer.write_string("solathon-v3")
    writer.write_pubkey(pk)
    writer.write_option(None, lambda w, v: w.write_u32(v))
    writer.write_option(99, lambda w, v: w.write_u32(v))
    writer.write_vec([10, 20, 30], lambda w, v: w.write_u16(v))

    raw = writer.to_bytes()
    reader = BorshReader(raw)
    assert reader.read_bool() is True
    assert reader.read_u8() == 255
    assert reader.read_i8() == -128
    assert reader.read_u16() == 65535
    assert reader.read_i16() == -32000
    assert reader.read_u32() == 4_000_000_000
    assert reader.read_i32() == -2_000_000_000
    assert reader.read_u64() == 2**64 - 1
    assert reader.read_i64() == -(2**62)
    assert reader.read_u128() == 2**120 + 7
    assert reader.read_i128() == -(2**120 + 7)
    assert reader.read_f32() == pytest.approx(1.5)
    assert reader.read_f64() == pytest.approx(3.141592653589793)
    assert reader.read_bytes() == b"\xde\xad\xbe\xef"
    assert reader.read_string() == "solathon-v3"
    assert reader.read_pubkey() == pk
    assert reader.read_option(lambda r: r.read_u32()) is None
    assert reader.read_option(lambda r: r.read_u32()) == 99
    assert reader.read_vec(lambda r: r.read_u16()) == [10, 20, 30]
    assert reader.remaining == 0


def test_anchor_discriminators() -> None:
    ix_disc = anchor_instruction_discriminator("initialize")
    acct_disc = anchor_account_discriminator("UserState")
    evt_disc = anchor_event_discriminator("TransferEvent")
    assert len(ix_disc) == 8
    assert len(acct_disc) == 8
    assert len(evt_disc) == 8
    # Known Anchor sha256("global:initialize")[:8]
    assert ix_disc == bytes([175, 175, 109, 31, 13, 152, 155, 237])


def test_address_lookup_table_instructions() -> None:
    authority = _pk(1)
    payer = _pk(2)
    slot = 123_456
    ix, table_pk = create_lookup_table(authority, payer, slot)
    derived_pk, bump = derive_lookup_table_address(authority, slot)
    assert table_pk == derived_pk
    assert ix.program_id == ADDRESS_LOOKUP_TABLE_PROGRAM_ID
    assert ix.data == struct.pack("<IQB", 0, slot, bump)

    ext_ix = extend_lookup_table(table_pk, authority, [_pk(3), _pk(4)], payer=payer)
    assert ext_ix.data == struct.pack("<IQ", 2, 2) + bytes(_pk(3)) + bytes(_pk(4))
    assert len(ext_ix.keys) == 4

    assert freeze_lookup_table(table_pk, authority).data == struct.pack("<I", 1)
    assert deactivate_lookup_table(table_pk, authority).data == struct.pack("<I", 3)
    close_ix = close_lookup_table(table_pk, authority, payer)
    assert close_ix.data == struct.pack("<I", 4)
    assert len(close_ix.keys) == 3


def test_stake_program_instructions() -> None:
    payer, stake, staker, withdrawer, vote = _pk(1), _pk(2), _pk(3), _pk(4), _pk(5)
    auth = Authorized(staker, withdrawer)
    ixs = create_stake_account(payer, stake, auth, 1_000_000, Lockup(0, 0, payer))
    assert len(ixs) == 2
    assert ixs[1].program_id == STAKE_PROGRAM_ID
    assert ixs[1].data[:4] == struct.pack("<I", 0)

    assert authorize_stake(stake, staker, _pk(6), StakeAuthorize.STAKER).data[
        :4
    ] == struct.pack("<I", 1)
    assert delegate_stake(stake, staker, vote).data == struct.pack("<I", 2)
    assert split_stake(stake, staker, _pk(7), 500_000).data == struct.pack(
        "<IQ", 3, 500_000
    )
    assert withdraw_stake(stake, withdrawer, payer, 500_000).data == struct.pack(
        "<IQ", 4, 500_000
    )
    assert deactivate_stake(stake, staker).data == struct.pack("<I", 5)
    assert merge_stake(stake, _pk(8), staker).data == struct.pack("<I", 7)


def test_token_and_token_2022_builders_and_parsers() -> None:
    mint, acct, dst, owner, delegate = _pk(10), _pk(11), _pk(12), _pk(13), _pk(14)

    # Space calculations
    assert get_mint_len([]) == 82
    assert get_mint_len([TokenExtensionType.TRANSFER_FEE_CONFIG]) == 166 + 4 + 108
    assert get_account_len([TokenExtensionType.IMMUTABLE_OWNER]) == 166 + 4

    # Transfer fee math (ceiling division + cap)
    assert calculate_transfer_fee(10_000, 100, 1_000_000) == 100
    assert calculate_transfer_fee(101, 100, 1_000_000) == 2  # ceil(101*100/10000) = 2
    assert calculate_transfer_fee(1_000_000, 500, 1_000) == 1_000

    # Core SPL builders
    assert initialize_mint(mint, 6, owner, owner).data[0] == 0
    assert initialize_mint2(mint, 6, owner).data[0] == 20
    assert initialize_account(acct, mint, owner).data == b"\x01"
    assert initialize_account2(acct, mint, owner).data[0] == 16
    assert initialize_account3(acct, mint, owner).data[0] == 18
    assert initialize_multisig(acct, [owner, delegate], 2).data == bytes([19, 2])
    assert transfer(acct, dst, owner, 50).data[0] == 3
    assert approve(acct, delegate, owner, 50).data[0] == 4
    assert approve_checked(acct, mint, delegate, owner, 50, 6).data[0] == 13
    assert revoke(acct, owner).data == b"\x05"
    assert set_authority(mint, owner, AuthorityType.MINT_TOKENS, None).data == bytes(
        [6, 0, 0]
    )
    assert mint_to(mint, acct, owner, 100).data[0] == 7
    assert mint_to_checked(mint, acct, owner, 100, 6).data[0] == 14
    assert burn(acct, mint, owner, 10).data[0] == 8
    assert burn_checked(acct, mint, owner, 10, 6).data[0] == 15
    assert close_account(acct, owner, owner).data == b"\x09"
    assert freeze_account(acct, mint, owner).data == b"\x0a"
    assert thaw_account(acct, mint, owner).data == b"\x0b"
    assert sync_native(acct).data == b"\x11"
    assert (
        recover_nested_associated_token_account(acct, mint, dst, acct, mint, owner).data
        == b"\x02"
    )

    # Token-2022 extension builders
    assert (
        initialize_transfer_fee_config(mint, owner, owner, 250, 5000).program_id
        == TOKEN_2022_PROGRAM_ID
    )
    assert transfer_checked_with_fee(acct, mint, dst, owner, 1000, 6, 25).data[
        :2
    ] == bytes([26, 1])
    assert withdraw_withheld_tokens_from_mint(mint, dst, owner).data == bytes([26, 2])
    assert withdraw_withheld_tokens_from_accounts(
        mint, dst, owner, [acct]
    ).data == bytes([26, 3, 1])
    assert harvest_withheld_tokens_to_mint(mint, [acct]).data == bytes([26, 4])
    assert initialize_mint_close_authority(mint, owner).data[0] == 25
    assert initialize_default_account_state(
        mint, TokenAccountState.FROZEN
    ).data == bytes([28, 0, 2])
    assert update_default_account_state(
        mint, owner, TokenAccountState.INITIALIZED
    ).data == bytes([28, 1, 1])
    assert initialize_immutable_owner(acct).data == b"\x16"
    assert enable_required_memo_transfers(acct, owner).data == bytes([30, 0])
    assert disable_required_memo_transfers(acct, owner).data == bytes([30, 1])
    assert initialize_non_transferable_mint(mint).data == bytes([32])
    assert initialize_permanent_delegate(mint, delegate).data[0] == 35
    assert initialize_interest_bearing_mint(mint, owner, 500).data[:2] == bytes([33, 0])
    assert update_interest_bearing_mint_rate(mint, owner, 250).data[:2] == bytes(
        [33, 1]
    )
    assert enable_cpi_guard(acct, owner).data == bytes([34, 0])
    assert disable_cpi_guard(acct, owner).data == bytes([34, 1])
    assert initialize_transfer_hook(mint, owner, _pk(99)).data[:2] == bytes([36, 0])
    assert initialize_metadata_pointer(mint, owner, mint).data[:2] == bytes([39, 0])
    assert (
        len(
            initialize_token_metadata(
                mint, owner, owner, "Test", "TST", "https://example.com"
            ).data
        )
        > 8
    )
    assert len(update_token_metadata_field(mint, owner, "custom", "val").data) > 8
    assert len(remove_token_metadata_key(mint, owner, "custom").data) > 8
    assert initialize_pausable_config(mint, owner).data[:2] == bytes([44, 0])
    assert pause_mint(mint, owner).data == bytes([44, 1])
    assert resume_mint(mint, owner).data == bytes([44, 2])

    # TLV parsers
    fee_raw = (
        bytes(owner)
        + bytes(delegate)
        + struct.pack("<Q", 777)
        + struct.pack("<QQH", 1, 5000, 100)
        + struct.pack("<QQH", 2, 10000, 200)
    )
    cfg = parse_transfer_fee_config(fee_raw)
    assert cfg.transfer_fee_config_authority == owner
    assert cfg.withdraw_withheld_authority == delegate
    assert cfg.withheld_amount == 777
    assert cfg.newer_transfer_fee.transfer_fee_basis_points == 200

    ptr = parse_metadata_pointer(bytes(owner) + bytes(mint))
    assert ptr.authority == owner and ptr.metadata_address == mint

    meta_w = BorshWriter()
    meta_w.write_pubkey(owner).write_pubkey(mint).write_string("Sol").write_string(
        "SOL"
    ).write_string("https://sol.io")
    meta_w.write_vec(
        [("k", "v")], lambda w, kv: (w.write_string(kv[0]), w.write_string(kv[1]))
    )
    parsed_meta = parse_token_metadata(meta_w.to_bytes())
    assert parsed_meta.name == "Sol"
    assert parsed_meta.additional_metadata == (("k", "v"),)


def test_nonce_account_decode_and_account_info_decoded_data() -> None:
    auth = Keypair().public_key
    nonce_bytes = bytes([42]) * 32
    raw_nonce = (
        struct.pack("<II", 1, 1) + bytes(auth) + nonce_bytes + struct.pack("<Q", 5000)
    )
    decoded = NonceAccount.from_account_data(raw_nonce)
    assert decoded.version == 1
    assert decoded.is_initialized
    assert decoded.authorized_pubkey == auth
    assert decoded.nonce == b58encode_str(nonce_bytes)
    assert decoded.fee_calculator_lamports_per_signature == 5000

    ixs = create_nonce_account(auth, _pk(2), auth, 1_500_000)
    assert len(ixs) == 2

    info = AccountInfo(
        {
            "lamports": 100,
            "owner": str(TOKEN_PROGRAM_ID),
            "executable": False,
            "rentEpoch": 0,
            "data": [base64.b64encode(b"hello-world").decode(), "base64"],
        }
    )
    assert info.decoded_data == b"hello-world"


def test_websocket_url_normalization() -> None:
    assert (
        normalize_ws_endpoint("https://api.devnet.solana.com")
        == "wss://api.devnet.solana.com"
    )
    assert normalize_ws_endpoint("http://127.0.0.1:8899") == "ws://127.0.0.1:8900"
    assert normalize_ws_endpoint("http://localhost:8899") == "ws://localhost:8900"
    assert (
        normalize_ws_endpoint("wss://custom.rpc.example/ws")
        == "wss://custom.rpc.example/ws"
    )
    with pytest.raises(ValueError):
        normalize_ws_endpoint("ftp://invalid")


def test_http_retry_and_client_high_level_helpers() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        body = json.loads(request.content)
        if body["method"] == "getHealth":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": "ok"}
            )
        if body["method"] == "getRecentPrioritizationFees":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": [
                        {"slot": 1, "prioritizationFee": 100},
                        {"slot": 2, "prioritizationFee": 500},
                        {"slot": 3, "prioritizationFee": 1000},
                        {"slot": 4, "prioritizationFee": 5000},
                    ],
                },
            )
        raise AssertionError(f"Unexpected method {body['method']}")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with Client(
        "https://rpc.example",
        http_client=http_client,
        max_retries=2,
        retry_backoff=0.0,
    ) as client:
        assert client.is_connected() is True
        assert attempts == 2
        assert client.estimate_priority_fee(percentile=50) == 1000
    http_client.close()


def test_signature_and_base58_edge_cases() -> None:
    raw = bytes(range(64))
    sig = Signature(raw)
    assert bytes(sig) == raw
    assert b58decode(str(sig)) == raw
    assert Signature(str(sig)) == sig
    with pytest.raises(ValueError):
        Signature(bytes(63))
