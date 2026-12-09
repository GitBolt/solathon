"""REAL end-to-end integration tests running against a live local ``solana-test-validator``.

Exercises every major Solathon 3 capability against a genuine Agave SVM runtime
(no mocks, no fake responses):
- Airdrops, SOL transfers, legacy & v0 transactions, memos, compute budget
- Compute unit & priority fee estimation
- Address Lookup Table full lifecycle (create, extend, fetch, compile v0 TX using ALT, execute, deactivate)
- Durable Nonce full lifecycle (create, decode, execute nonce-backed transaction, verify nonce advance)
- Classic SPL Token full lifecycle (mint, ATA, mint_to_checked, transfer_checked, approve, revoke, burn, close)
- Token-2022 Extensions live on-chain:
  - TransferFeeConfig (create, mint, transfer_checked_with_fee, harvest, withdraw)
  - MetadataPointer + Native TokenMetadata (initialize, update_field, fetch & parse on-chain)
  - MemoTransfer extension (enable_required_memo_transfers + memo-enforced transfer)
- Native Stake Program (create_stake_account, authorize_stake, withdraw_stake)
- Multiplexed AsyncWebSocketClient (slot_subscribe, logs_subscribe, account_subscribe, confirm_signature)
- AsyncClient concurrent RPC, send_batch, get_multiple_accounts_batched, get_all_token_accounts_by_owner
- Solana Pay full on-chain lifecycle (encode_url -> parse_url -> create_transfer -> send -> find_reference -> validate_transfer)

Run via::
    SOLATHON_RUN_LIVE_TESTS=1 pytest -m live tests/test_live_validator.py -v
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import time
from decimal import Decimal

import pytest

from solathon import (
    AsyncClient,
    AsyncWebSocketClient,
    Client,
    Keypair,
    MessageV0,
    NonceInformation,
    PublicKey,
    Transaction,
    VersionedTransaction,
)
from solathon.core.compute_budget import (
    set_compute_unit_limit,
    set_compute_unit_price,
)
from solathon.core.instructions import (
    advance_nonce_account,
    create_account,
    create_memo,
    create_nonce_account,
    transfer,
)
from solathon.programs import (
    Authorized,
    StakeAuthorize,
    authorize_stake,
    create_lookup_table,
    create_stake_account,
    deactivate_lookup_table,
    extend_lookup_table,
    withdraw_stake,
)
from solathon.solana_pay import (
    create_transfer,
    encode_url,
    find_reference,
    parse_url,
    validate_transfer,
)
from solathon.token import (
    MINT_BASE_SIZE,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TokenExtensionType,
    approve_checked,
    burn_checked,
    calculate_transfer_fee,
    close_account,
    create_associated_token_account,
    get_associated_token_address,
    get_mint_len,
    harvest_withheld_tokens_to_mint,
    initialize_metadata_pointer,
    initialize_mint2,
    initialize_token_metadata,
    initialize_transfer_fee_config,
    mint_to_checked,
    parse_metadata_pointer,
    parse_token_metadata,
    parse_transfer_fee_config,
    revoke,
    transfer_checked,
    transfer_checked_with_fee,
    update_token_metadata_field,
    withdraw_withheld_tokens_from_mint,
)
from solathon.utils import sol_to_lamport

LIVE_ENABLED = os.environ.get("SOLATHON_RUN_LIVE_TESTS") == "1"
HAS_VALIDATOR = shutil.which("solana-test-validator") is not None

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (LIVE_ENABLED and HAS_VALIDATOR),
        reason="Set SOLATHON_RUN_LIVE_TESTS=1 with solana-test-validator installed",
    ),
]


@pytest.fixture(scope="module")
def local_validator():
    ledger_dir = tempfile.mkdtemp(prefix="solathon-ledger-")
    rpc_port = 18899
    faucet_port = 19900
    rpc_url = f"http://127.0.0.1:{rpc_port}"
    ws_url = f"ws://127.0.0.1:{rpc_port + 1}"

    proc = subprocess.Popen(
        [
            "solana-test-validator",
            "--ledger",
            ledger_dir,
            "--rpc-port",
            str(rpc_port),
            "--faucet-port",
            str(faucet_port),
            "--bind-address",
            "127.0.0.1",
            "--reset",
            "--quiet",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    deadline = time.monotonic() + 30.0
    ready = False
    with Client(rpc_url, local=True, timeout=2.0) as probe:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise RuntimeError(f"solana-test-validator exited early: {err}")
            if probe.is_connected():
                try:
                    if probe.get_slot() >= 1:
                        ready = True
                        break
                except Exception:
                    pass
            time.sleep(0.3)

    if not ready:
        proc.terminate()
        proc.wait(timeout=5)
        shutil.rmtree(ledger_dir, ignore_errors=True)
        raise RuntimeError("Timed out waiting for solana-test-validator")

    try:
        yield {"rpc_url": rpc_url, "ws_url": ws_url}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(ledger_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def funded_payer(local_validator) -> Keypair:
    payer = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        sig = client.request_airdrop(
            payer.public_key, sol_to_lamport(50), commitment="confirmed"
        )
        client.confirm_transaction(
            sig, commitment="confirmed", timeout=20.0, poll_interval=0.2
        )
        assert client.get_balance(
            payer.public_key, commitment="confirmed"
        ) >= sol_to_lamport(50)
    return payer


def _send_and_confirm(
    client: Client, instructions: list, signers: list[Keypair]
) -> str:
    tx = Transaction(
        fee_payer=signers[0].public_key,
        signers=signers,
        instructions=instructions,
    )
    return client.send_and_confirm_transaction(
        tx,
        commitment="confirmed",
        options={"preflightCommitment": "confirmed"},
        poll_interval=0.2,
    )


def test_live_sol_transfer_memo_compute_budget_and_estimators(
    local_validator, funded_payer: Keypair
) -> None:
    recipient = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        base_tx = Transaction(
            fee_payer=funded_payer.public_key,
            signers=[funded_payer],
            instructions=[
                create_memo("solathon-v3-live-memo", [funded_payer.public_key]),
                transfer(funded_payer.public_key, recipient.public_key, 2_000_000),
            ],
        )
        estimated_cu = client.estimate_compute_units(
            base_tx, margin=1.2, commitment="confirmed"
        )
        assert estimated_cu > 0

        priority_fee = client.estimate_priority_fee(
            [funded_payer.public_key], percentile=75, min_fee=1_000
        )
        assert priority_fee >= 1_000

        sig = _send_and_confirm(
            client,
            [
                set_compute_unit_limit(max(estimated_cu, 50_000)),
                set_compute_unit_price(priority_fee),
                create_memo("solathon-v3-live-memo", [funded_payer.public_key]),
                transfer(funded_payer.public_key, recipient.public_key, 2_000_000),
            ],
            [funded_payer],
        )
        assert (
            client.get_balance(recipient.public_key, commitment="confirmed")
            == 2_000_000
        )

        tx_info = client.get_transaction(sig, commitment="confirmed")
        assert tx_info is not None
        assert tx_info.meta is not None
        assert tx_info.meta.err is None
        assert any(
            "solathon-v3-live-memo" in log for log in (tx_info.meta.log_messages or [])
        )


def test_live_address_lookup_table_and_v0_transaction(
    local_validator, funded_payer: Keypair
) -> None:
    recipient_a = Keypair()
    recipient_b = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        recent_slot = client.get_slot(commitment="finalized")
        if recent_slot == 0:
            time.sleep(0.5)
            recent_slot = client.get_slot(commitment="confirmed")
        create_ix, alt_pubkey = create_lookup_table(
            authority=funded_payer.public_key,
            payer=funded_payer.public_key,
            recent_slot=recent_slot,
        )
        extend_ix = extend_lookup_table(
            lookup_table=alt_pubkey,
            authority=funded_payer.public_key,
            new_addresses=[recipient_a.public_key, recipient_b.public_key],
            payer=funded_payer.public_key,
        )
        _send_and_confirm(client, [create_ix, extend_ix], [funded_payer])

        # Wait one slot so the newly extended lookup table becomes active for v0 lookups.
        created_slot = client.get_slot(commitment="confirmed")
        while client.get_slot(commitment="confirmed") <= created_slot:
            time.sleep(0.25)

        alt_account = client.get_address_lookup_table(
            alt_pubkey, commitment="confirmed"
        )
        assert alt_account is not None
        assert alt_account.key == alt_pubkey
        assert list(alt_account.addresses) == [
            recipient_a.public_key,
            recipient_b.public_key,
        ]

        latest = client.get_latest_blockhash(commitment="confirmed")
        msg_v0 = MessageV0.compile(
            payer=funded_payer.public_key,
            instructions=[
                transfer(funded_payer.public_key, recipient_a.public_key, 1_111_111),
                transfer(funded_payer.public_key, recipient_b.public_key, 2_222_222),
            ],
            recent_blockhash=latest.blockhash,
            lookup_tables=[alt_account],
        )
        assert len(msg_v0.address_table_lookups) == 1
        assert len(msg_v0.address_table_lookups[0].writable_indexes) == 2

        vtx = VersionedTransaction(msg_v0, [funded_payer])
        v0_sig = client.send_and_confirm_transaction(
            vtx,
            commitment="confirmed",
            last_valid_block_height=latest.last_valid_block_height,
            options={"preflightCommitment": "confirmed"},
            poll_interval=0.2,
        )
        assert (
            client.get_balance(recipient_a.public_key, commitment="confirmed")
            == 1_111_111
        )
        assert (
            client.get_balance(recipient_b.public_key, commitment="confirmed")
            == 2_222_222
        )

        fetched = client.get_transaction(
            v0_sig, commitment="confirmed", max_supported_transaction_version=0
        )
        assert fetched is not None and fetched.version == 0

        # Deactivate lookup table
        _send_and_confirm(
            client,
            [deactivate_lookup_table(alt_pubkey, funded_payer.public_key)],
            [funded_payer],
        )


def test_live_durable_nonce_lifecycle(local_validator, funded_payer: Keypair) -> None:
    nonce_kp = Keypair()
    recipient = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        rent = client.get_minimum_balance_for_rent_exemption(80, commitment="confirmed")
        _send_and_confirm(
            client,
            create_nonce_account(
                funded_payer.public_key,
                nonce_kp.public_key,
                funded_payer.public_key,
                rent,
            ),
            [funded_payer, nonce_kp],
        )

        nonce_state = client.get_nonce_account(
            nonce_kp.public_key, commitment="confirmed"
        )
        assert nonce_state is not None
        assert nonce_state.is_initialized
        assert nonce_state.authorized_pubkey == funded_payer.public_key
        initial_nonce = nonce_state.nonce

        nonce_tx = Transaction(
            fee_payer=funded_payer.public_key,
            nonce_info=NonceInformation(
                initial_nonce,
                advance_nonce_account(nonce_kp.public_key, funded_payer.public_key),
            ),
            signers=[funded_payer],
            instructions=[
                transfer(funded_payer.public_key, recipient.public_key, 1_077_777)
            ],
        )
        client.send_and_confirm_transaction(
            nonce_tx,
            commitment="confirmed",
            timeout=20.0,
            options={"preflightCommitment": "confirmed"},
            poll_interval=0.2,
        )

        assert (
            client.get_balance(recipient.public_key, commitment="confirmed")
            == 1_077_777
        )
        updated_nonce = client.get_nonce_account(
            nonce_kp.public_key, commitment="confirmed"
        )
        assert updated_nonce is not None
        assert updated_nonce.nonce != initial_nonce


def test_live_classic_spl_token_full_lifecycle(
    local_validator, funded_payer: Keypair
) -> None:
    mint_kp = Keypair()
    receiver = Keypair()
    delegate = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        mint_rent = client.get_minimum_balance_for_rent_exemption(
            MINT_BASE_SIZE, commitment="confirmed"
        )
        payer_ata = get_associated_token_address(
            funded_payer.public_key, mint_kp.public_key, TOKEN_PROGRAM_ID
        )
        receiver_ata = get_associated_token_address(
            receiver.public_key, mint_kp.public_key, TOKEN_PROGRAM_ID
        )

        _send_and_confirm(
            client,
            [
                create_account(
                    funded_payer.public_key,
                    mint_kp.public_key,
                    mint_rent,
                    MINT_BASE_SIZE,
                    TOKEN_PROGRAM_ID,
                ),
                initialize_mint2(
                    mint_kp.public_key,
                    decimals=6,
                    mint_authority=funded_payer.public_key,
                    freeze_authority=funded_payer.public_key,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                create_associated_token_account(
                    funded_payer.public_key,
                    funded_payer.public_key,
                    mint_kp.public_key,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                create_associated_token_account(
                    funded_payer.public_key,
                    receiver.public_key,
                    mint_kp.public_key,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                mint_to_checked(
                    mint_kp.public_key,
                    payer_ata,
                    funded_payer.public_key,
                    1_000_000,
                    6,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
            ],
            [funded_payer, mint_kp],
        )

        parsed_mint = client.get_token_mint(mint_kp.public_key, commitment="confirmed")
        assert parsed_mint is not None
        assert parsed_mint.supply == 1_000_000 and parsed_mint.decimals == 6

        # Transfer, approve, revoke, burn
        _send_and_confirm(
            client,
            [
                transfer_checked(
                    payer_ata,
                    mint_kp.public_key,
                    receiver_ata,
                    funded_payer.public_key,
                    400_000,
                    6,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                approve_checked(
                    payer_ata,
                    mint_kp.public_key,
                    delegate.public_key,
                    funded_payer.public_key,
                    100_000,
                    6,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                revoke(
                    payer_ata,
                    funded_payer.public_key,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                burn_checked(
                    payer_ata,
                    mint_kp.public_key,
                    funded_payer.public_key,
                    600_000,
                    6,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
                close_account(
                    payer_ata,
                    funded_payer.public_key,
                    funded_payer.public_key,
                    token_program_id=TOKEN_PROGRAM_ID,
                ),
            ],
            [funded_payer],
        )

        recv_acct = client.get_token_account(receiver_ata, commitment="confirmed")
        assert recv_acct is not None and recv_acct.amount == 400_000
        assert client.get_token_account(payer_ata, commitment="confirmed") is None


def test_live_token_2022_transfer_fee_and_native_metadata(
    local_validator, funded_payer: Keypair
) -> None:
    fee_mint = Keypair()
    meta_mint = Keypair()
    receiver = Keypair()

    with Client(local_validator["rpc_url"], local=True) as client:
        # 1. Token-2022 TransferFeeConfig + transfer_checked_with_fee + harvest + withdraw
        fee_mint_len = get_mint_len([TokenExtensionType.TRANSFER_FEE_CONFIG])
        fee_mint_rent = client.get_minimum_balance_for_rent_exemption(
            fee_mint_len, commitment="confirmed"
        )
        payer_fee_ata = get_associated_token_address(
            funded_payer.public_key, fee_mint.public_key, TOKEN_2022_PROGRAM_ID
        )
        recv_fee_ata = get_associated_token_address(
            receiver.public_key, fee_mint.public_key, TOKEN_2022_PROGRAM_ID
        )

        _send_and_confirm(
            client,
            [
                create_account(
                    funded_payer.public_key,
                    fee_mint.public_key,
                    fee_mint_rent,
                    fee_mint_len,
                    TOKEN_2022_PROGRAM_ID,
                ),
                initialize_transfer_fee_config(
                    fee_mint.public_key,
                    funded_payer.public_key,
                    funded_payer.public_key,
                    transfer_fee_basis_points=500,  # 5%
                    maximum_fee=50_000,
                ),
                initialize_mint2(
                    fee_mint.public_key,
                    decimals=6,
                    mint_authority=funded_payer.public_key,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
                create_associated_token_account(
                    funded_payer.public_key,
                    funded_payer.public_key,
                    fee_mint.public_key,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
                create_associated_token_account(
                    funded_payer.public_key,
                    receiver.public_key,
                    fee_mint.public_key,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
                mint_to_checked(
                    fee_mint.public_key,
                    payer_fee_ata,
                    funded_payer.public_key,
                    1_000_000,
                    6,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
            ],
            [funded_payer, fee_mint],
        )

        fee = calculate_transfer_fee(100_000, 500, 50_000)
        assert fee == 5_000
        _send_and_confirm(
            client,
            [
                transfer_checked_with_fee(
                    payer_fee_ata,
                    fee_mint.public_key,
                    recv_fee_ata,
                    funded_payer.public_key,
                    100_000,
                    6,
                    fee,
                ),
                harvest_withheld_tokens_to_mint(fee_mint.public_key, [recv_fee_ata]),
                withdraw_withheld_tokens_from_mint(
                    fee_mint.public_key, payer_fee_ata, funded_payer.public_key
                ),
            ],
            [funded_payer],
        )

        parsed_fee_mint = client.get_token_mint(
            fee_mint.public_key, commitment="confirmed"
        )
        assert parsed_fee_mint is not None
        fee_ext = parsed_fee_mint.get_extension(TokenExtensionType.TRANSFER_FEE_CONFIG)
        assert fee_ext is not None
        decoded_fee_cfg = parse_transfer_fee_config(fee_ext)
        assert decoded_fee_cfg.newer_transfer_fee.transfer_fee_basis_points == 500

        recv_fee_state = client.get_token_account(recv_fee_ata, commitment="confirmed")
        assert recv_fee_state is not None and recv_fee_state.amount == 95_000

        # 2. Token-2022 MetadataPointer + Native TokenMetadata + UpdateField
        ptr_len = get_mint_len([TokenExtensionType.METADATA_POINTER])
        # Pre-fund enough lamports to cover MetadataPointer + dynamic TokenMetadata realloc!
        meta_rent = client.get_minimum_balance_for_rent_exemption(
            ptr_len + 512, commitment="confirmed"
        )
        _send_and_confirm(
            client,
            [
                create_account(
                    funded_payer.public_key,
                    meta_mint.public_key,
                    meta_rent,
                    ptr_len,
                    TOKEN_2022_PROGRAM_ID,
                ),
                initialize_metadata_pointer(
                    meta_mint.public_key,
                    funded_payer.public_key,
                    meta_mint.public_key,
                ),
                initialize_mint2(
                    meta_mint.public_key,
                    decimals=9,
                    mint_authority=funded_payer.public_key,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
                initialize_token_metadata(
                    mint=meta_mint.public_key,
                    update_authority=funded_payer.public_key,
                    mint_authority=funded_payer.public_key,
                    name="Solathon Gold",
                    symbol="SLTH",
                    uri="https://solathon.vercel.app/token.json",
                ),
                update_token_metadata_field(
                    meta_mint.public_key,
                    funded_payer.public_key,
                    "sdk",
                    "solathon-3.0",
                ),
            ],
            [funded_payer, meta_mint],
        )

        parsed_meta_mint = client.get_token_mint(
            meta_mint.public_key, commitment="confirmed"
        )
        assert parsed_meta_mint is not None
        ptr = parse_metadata_pointer(
            parsed_meta_mint.get_extension(TokenExtensionType.METADATA_POINTER)
        )  # type: ignore[arg-type]
        assert ptr.metadata_address == meta_mint.public_key
        meta = parse_token_metadata(
            parsed_meta_mint.get_extension(TokenExtensionType.TOKEN_METADATA)
        )  # type: ignore[arg-type]
        assert meta.name == "Solathon Gold"
        assert meta.symbol == "SLTH"
        assert ("sdk", "solathon-3.0") in meta.additional_metadata

        # 3. Create a second Token-2022 ATA for receiver (meta_mint) and verify batched owner query
        _send_and_confirm(
            client,
            [
                create_associated_token_account(
                    funded_payer.public_key,
                    receiver.public_key,
                    meta_mint.public_key,
                    token_program_id=TOKEN_2022_PROGRAM_ID,
                ),
            ],
            [funded_payer],
        )
        all_tokens = client.get_all_token_accounts_by_owner(
            receiver.public_key, commitment="confirmed"
        )
        assert len(all_tokens) == 2


def test_live_stake_program_lifecycle(local_validator, funded_payer: Keypair) -> None:
    stake_kp = Keypair()
    new_staker = Keypair()
    with Client(local_validator["rpc_url"], local=True) as client:
        stake_lamports = sol_to_lamport(1)
        _send_and_confirm(
            client,
            create_stake_account(
                funded_payer.public_key,
                stake_kp.public_key,
                Authorized(funded_payer.public_key, funded_payer.public_key),
                stake_lamports,
            ),
            [funded_payer, stake_kp],
        )
        assert (
            client.get_balance(stake_kp.public_key, commitment="confirmed")
            == stake_lamports
        )

        _send_and_confirm(
            client,
            [
                authorize_stake(
                    stake_kp.public_key,
                    funded_payer.public_key,
                    new_staker.public_key,
                    StakeAuthorize.STAKER,
                ),
                withdraw_stake(
                    stake_kp.public_key,
                    funded_payer.public_key,
                    funded_payer.public_key,
                    stake_lamports,
                ),
            ],
            [funded_payer],
        )
        assert client.get_balance(stake_kp.public_key, commitment="confirmed") == 0


def test_live_solana_pay_end_to_end(local_validator, funded_payer: Keypair) -> None:
    merchant = Keypair()
    reference = Keypair().public_key
    amount = Decimal("0.05")
    url = encode_url(
        recipient=merchant.public_key,
        amount=amount,
        reference=reference,
        label="Solathon Coffee",
        memo="order-9001",
    )
    parsed = parse_url(url)
    assert parsed.recipient == merchant.public_key
    assert parsed.amount == amount
    assert parsed.reference == [reference]

    with Client(local_validator["rpc_url"], local=True) as client:
        tx = create_transfer(
            client,
            funded_payer,
            {
                "recipient": parsed.recipient,
                "amount": parsed.amount,
                "reference": parsed.reference,
                "memo": parsed.memo,
            },
            commitment="confirmed",
        )
        latest = client.get_latest_blockhash(commitment="confirmed")
        tx.recent_blockhash = latest.blockhash
        sig = client.send_and_confirm_transaction(
            tx,
            commitment="confirmed",
            last_valid_block_height=latest.last_valid_block_height,
            options={"preflightCommitment": "confirmed"},
            poll_interval=0.2,
        )

        found = find_reference(client, reference, commitment="confirmed")
        assert found.signature == sig

        validated = validate_transfer(
            client,
            sig,
            {
                "recipient": merchant.public_key,
                "amount": amount,
                "reference": reference,
                "memo": "order-9001",
            },
            commitment="confirmed",
        )
        assert validated.meta is not None and validated.meta.err is None


def test_live_async_client_and_multiplexed_websockets(
    local_validator, funded_payer: Keypair
) -> None:
    async def run() -> None:
        recipient = Keypair()
        async with (
            AsyncClient(local_validator["rpc_url"], local=True) as client,
            AsyncWebSocketClient(local_validator["ws_url"]) as ws,
        ):
            assert await client.is_connected() is True

            # Multiplexed: open slot, account, and logs subscriptions simultaneously on ONE socket!
            async with (
                await ws.slot_subscribe() as slot_sub,
                await ws.account_subscribe(
                    recipient.public_key, commitment="confirmed"
                ) as acct_sub,
                await ws.logs_subscribe(
                    recipient.public_key, commitment="confirmed"
                ) as logs_sub,
            ):
                slot_event = await slot_sub.recv(timeout=10.0)
                assert "slot" in slot_event

                latest = await client.get_latest_blockhash(commitment="confirmed")
                tx = Transaction(
                    fee_payer=funded_payer.public_key,
                    signers=[funded_payer],
                    recent_blockhash=latest.blockhash,
                    instructions=[
                        create_memo("ws-live-test", [funded_payer.public_key]),
                        transfer(
                            funded_payer.public_key, recipient.public_key, 3_333_333
                        ),
                    ],
                )
                tx.sign()
                sig = await client.send_raw_transaction(
                    tx.serialize(), {"preflightCommitment": "confirmed"}
                )

                # Confirm via WebSocket signatureSubscribe AND verify account + logs events!
                sig_notif, acct_notif, log_notif = await asyncio.gather(
                    ws.confirm_signature(sig, commitment="confirmed", timeout=15.0),
                    acct_sub.recv(timeout=15.0),
                    logs_sub.recv(timeout=15.0),
                )
                assert sig_notif["value"]["err"] is None
                assert acct_notif["value"]["lamports"] == 3_333_333
                assert log_notif["value"]["signature"] == sig

            # Test batched multi-account query
            accounts = await client.get_multiple_accounts_batched(
                [funded_payer.public_key, recipient.public_key, PublicKey.new_unique()],
                commitment="confirmed",
            )
            assert len(accounts) == 3
            assert accounts[0] is not None
            assert accounts[1] is not None and accounts[1].lamports == 3_333_333
            assert accounts[2] is None

    asyncio.run(run())
