"""REAL live integration tests against public Solana Devnet & local Solana CLI.

Uses the local Solana CLI keypair (``~/.config/solana/id.json``) to:
- Query real Devnet RPC methods (health, version, slot, epoch, balance, prioritization fees, batching)
- Send a real legacy transaction (self-transfer + Memo + Compute Budget) and verify via ``solana confirm`` CLI!
- Send a real Versioned v0 transaction on Devnet and read it back via ``get_transaction``!
- Stream live Devnet slots over ``wss://api.devnet.solana.com`` via ``AsyncWebSocketClient``!

Run via::
    SOLATHON_RUN_DEVNET_TESTS=1 pytest -m live tests/test_live_devnet.py -v
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from solathon import (
    AsyncWebSocketClient,
    Client,
    Keypair,
    MessageV0,
    Transaction,
    VersionedTransaction,
)
from solathon.core.compute_budget import (
    set_compute_unit_limit,
    set_compute_unit_price,
)
from solathon.core.instructions import create_memo, transfer

DEVNET_RPC = os.environ.get("SOLANA_DEVNET_RPC", "https://api.devnet.solana.com")
KEYPAIR_PATH = Path(
    os.environ.get("SOLANA_KEYPAIR", "~/.config/solana/id.json")
).expanduser()

DEVNET_ENABLED = os.environ.get("SOLATHON_RUN_DEVNET_TESTS") == "1"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not (DEVNET_ENABLED and KEYPAIR_PATH.exists()),
        reason="Set SOLATHON_RUN_DEVNET_TESTS=1 with ~/.config/solana/id.json available",
    ),
]


def test_devnet_live_rpc_and_batch() -> None:
    payer = Keypair.from_file(KEYPAIR_PATH)
    with Client(DEVNET_RPC, max_retries=3, retry_backoff=0.5) as client:
        assert client.is_connected() is True
        version, slot, epoch_info = client.send_batch(
            [
                ("getVersion", []),
                ("getSlot", [{"commitment": "confirmed"}]),
                ("getEpochInfo", [{"commitment": "confirmed"}]),
            ]
        )
        assert "solana-core" in version
        assert isinstance(slot, int) and slot > 0
        assert epoch_info["epoch"] > 0

        balance = client.get_balance(payer.public_key, commitment="confirmed")
        assert balance > 10_000_000  # at least 0.01 SOL on devnet

        fee = client.estimate_priority_fee([payer.public_key], percentile=50)
        assert isinstance(fee, int) and fee >= 0


def test_devnet_live_legacy_and_v0_transactions_verified_by_solana_cli() -> None:
    payer = Keypair.from_file(KEYPAIR_PATH)
    with Client(DEVNET_RPC, max_retries=3, retry_backoff=0.5) as client:
        # 1. Legacy TX (self-transfer 1000 lamports + memo + compute budget)
        legacy_tx = Transaction(
            fee_payer=payer.public_key,
            signers=[payer],
            instructions=[
                set_compute_unit_limit(50_000),
                set_compute_unit_price(1_000),
                create_memo("solathon-3.0-devnet-legacy", [payer.public_key]),
                transfer(payer.public_key, payer.public_key, 1_000),
            ],
        )
        legacy_sig = client.send_and_confirm_transaction(
            legacy_tx,
            commitment="confirmed",
            options={"preflightCommitment": "confirmed"},
            poll_interval=1.0,
        )

        # Cross-verify with the real local Solana CLI!
        if shutil.which("solana"):
            cli_out = subprocess.run(
                ["solana", "confirm", "--url", DEVNET_RPC, legacy_sig],
                capture_output=True,
                text=True,
                check=True,
            )
            assert "Confirmed" in cli_out.stdout or "Finalized" in cli_out.stdout

        # 2. Versioned v0 TX on Devnet
        latest = client.get_latest_blockhash(commitment="confirmed")
        v0_msg = MessageV0.compile(
            payer=payer.public_key,
            instructions=[
                set_compute_unit_limit(50_000),
                create_memo("solathon-3.0-devnet-v0", [payer.public_key]),
                transfer(payer.public_key, payer.public_key, 1_000),
            ],
            recent_blockhash=latest.blockhash,
        )
        v0_tx = VersionedTransaction(v0_msg, [payer])
        v0_sig = client.send_and_confirm_transaction(
            v0_tx,
            commitment="confirmed",
            last_valid_block_height=latest.last_valid_block_height,
            options={"preflightCommitment": "confirmed"},
            poll_interval=1.0,
        )

        tx_info = client.get_transaction(
            v0_sig, commitment="confirmed", max_supported_transaction_version=0
        )
        assert tx_info is not None
        assert tx_info.version == 0
        assert tx_info.meta is not None and tx_info.meta.err is None


def test_devnet_live_websocket_slot_subscription() -> None:
    async def run() -> None:
        async with AsyncWebSocketClient(DEVNET_RPC) as ws:
            async with await ws.slot_subscribe() as sub:
                event = await sub.recv(timeout=15.0)
                assert isinstance(event, dict)
                assert isinstance(event.get("slot"), int) and event["slot"] > 0

    asyncio.run(run())
