<p align="center">
  <img alt="Solathon logo" src="https://solathon.vercel.app/solathon.svg" width="120">
</p>

<h1 align="center">Solathon</h1>

<p align="center">
  <strong>The fastest 100% pure-Python Solana SDK</strong> — zero Rust/solders bindings, HTTP/2 JSON-RPC, multiplexed WebSocket PubSub, v0/v1 transactions, complete SPL Token &amp; Token-2022 extensions, ALT, Stake, Borsh, and Solana Pay.
</p>

<p align="center">
  <a href="https://pypi.org/project/solathon/"><img src="https://badge.fury.io/py/solathon.svg" alt="PyPI version"></a>
  <a href="https://github.com/GitBolt/solathon/actions/workflows/tests.yml"><img src="https://github.com/GitBolt/solathon/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://solathon.vercel.app"><img src="https://img.shields.io/badge/docs-solathon.vercel.app-7c3aed" alt="Documentation"></a>
  <a href="https://github.com/GitBolt/solathon/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-yellow.svg" alt="MIT License"></a>
</p>

## Why Solathon 3?

- **100% Pure Python — Zero Rust / `solders` Dependency**: Universal `py3-none-any` wheels with only 3 core dependencies (`httpx`, `pynacl`, `websockets`). No Rust toolchain or multi-megabyte platform-specific binaries.
- **Blazing Pure-Python Performance**: Built from scratch with `__slots__` across all core primitives and response models, a 2.4× faster Base58 lookup-table engine, a binary Jacobi symbol Ed25519 curve check (~35 µs, 100% `curve25519-dalek` exact), cursor-based `shortvec` decoding, and zero Base58 roundtrips on compiled instructions.
- **Multiplexed WebSocket PubSub**: Stream `slotSubscribe`, `accountSubscribe`, `logsSubscribe`, `programSubscribe`, `signatureSubscribe`, `blockSubscribe`, `rootSubscribe`, `slotsUpdatesSubscribe`, and `voteSubscribe` concurrently over a single shared socket — plus instant `confirm_signature()`.
- **Complete Modern Transactions**: Legacy, v0 with full Address Lookup Table (ALT) lifecycle (`create_lookup_table`, `extend_lookup_table`, `freeze_lookup_table`, `deactivate_lookup_table`, `close_lookup_table`), Durable Nonces (`create_nonce_account`, `NonceAccount`, `NonceInformation`), and experimental SIMD-0385 v1 (`MessageV1`, `TransactionConfig`).
- **Complete SPL Token & Token-2022 Extensions**: Program-aware ATAs, minting, burning, freezing, multisig, TransferFee (`calculate_transfer_fee`, `transfer_checked_with_fee`, harvest/withdraw), `MetadataPointer` + native `TokenMetadata`, `MemoTransfer`, `Pausable`, `PermanentDelegate`, `InterestBearing`, `NonTransferable`, `CpiGuard`, `TransferHook`, plus structured & opaque TLV decoders.
- **Developer Ergonomics**: Matching `Client` and `AsyncClient`, HTTP/2 & automatic retry/backoff, `estimate_compute_units()`, `estimate_priority_fee()`, `get_multiple_accounts_batched()`, `BorshWriter`/`BorshReader`, Anchor 8-byte discriminators, Native Stake Program, and full Solana Pay support.

## Installation

```bash
pip install solathon
```

Optional extras:

```bash
pip install "solathon[http2]"   # HTTP/2 multiplexing
pip install "solathon[qr]"      # Solana Pay QR rendering
```

## Benchmarks (Pure Python 3.13)

| Operation | Latency | Throughput |
| --- | ---: | ---: |
| `PublicKey(bytes)` | **0.22 µs** | 4,534,839 ops/sec |
| `str(PublicKey)` (cached) | **0.11 µs** | 9,089,773 ops/sec |
| Base58 encode (32 bytes) | **3.38 µs** | 295,663 ops/sec |
| Pure-Python PDA (`find_program_address`) | **38.85 µs** | 25,740 ops/sec |
| Legacy TX build + sign + serialize | **277.45 µs** | 3,604 ops/sec (7.2× faster than v2) |
| Legacy / v0 ALT TX `from_buffer` | **13.21 µs** | 75,694 ops/sec |
| Borsh write + read roundtrip | **2.27 µs** | 440,203 ops/sec |

Run `python example/benchmark.py` to reproduce on your machine.

## Quickstart

### Sync & Async RPC with Priority Fee & CU Estimation

```python
from solathon import Client, Keypair, PublicKey, Transaction
from solathon.core.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solathon.core.instructions import create_memo, transfer

sender = Keypair.from_file("~/.config/solana/id.json")
recipient = PublicKey("B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai")

with Client("https://api.devnet.solana.com", max_retries=3) as client:
    fee = client.estimate_priority_fee([sender.public_key], percentile=75)
    tx = Transaction(
        fee_payer=sender.public_key,
        signers=[sender],
        instructions=[
            set_compute_unit_limit(50_000),
            set_compute_unit_price(fee),
            create_memo("solathon-3", [sender.public_key]),
            transfer(sender.public_key, recipient, 10_000),
        ],
    )
    signature = client.send_and_confirm_transaction(
        tx,
        commitment="confirmed",
        options={"preflightCommitment": "confirmed"},
    )

print("Confirmed:", signature)
```

### Multiplexed WebSocket PubSub

```python
import asyncio
from solathon import AsyncWebSocketClient


async def main() -> None:
    async with AsyncWebSocketClient("https://api.devnet.solana.com") as ws:
        async with await ws.slot_subscribe() as slots:
            event = await slots.recv(timeout=15.0)
            print("Live Devnet slot:", event["slot"])


asyncio.run(main())
```

### Versioned v0 Transactions with Address Lookup Tables

```python
from solathon import Client, Keypair, MessageV0, VersionedTransaction
from solathon.programs import create_lookup_table, extend_lookup_table

with Client("https://api.devnet.solana.com") as client:
    alt = client.get_address_lookup_table(lookup_table_pubkey, commitment="confirmed")
    latest = client.get_latest_blockhash(commitment="confirmed")
    message = MessageV0.compile(
        payer=payer.public_key,
        instructions=instructions,
        recent_blockhash=latest.blockhash,
        lookup_tables=[alt],
    )
    vtx = VersionedTransaction(message, [payer])
    sig = client.send_and_confirm_transaction(
        vtx,
        commitment="confirmed",
        last_valid_block_height=latest.last_valid_block_height,
    )
```

### Token-2022 Extensions & Native On-Mint Metadata

```python
from solathon.token import (
    TOKEN_2022_PROGRAM_ID,
    TokenExtensionType,
    get_mint_len,
    initialize_metadata_pointer,
    initialize_mint2,
    initialize_token_metadata,
    parse_token_metadata,
)

mint_state = client.get_token_mint(mint_pubkey, commitment="confirmed")
metadata = parse_token_metadata(
    mint_state.get_extension(TokenExtensionType.TOKEN_METADATA)
)
print(metadata.name, metadata.symbol, metadata.uri)
```

### Borsh & Anchor Programs

```python
from solathon import BorshReader, BorshWriter, anchor_instruction_discriminator

ix_data = (
    BorshWriter()
    .write_fixed_bytes(anchor_instruction_discriminator("initialize"))
    .write_u64(1_000_000)
    .write_string("my-vault")
    .to_bytes()
)
```

## Documentation & Live Testing

- Full documentation: [solathon.vercel.app](https://solathon.vercel.app)
- Runnable examples: [example/](https://github.com/GitBolt/solathon/tree/master/example)
- Changelog: [CHANGELOG.md](https://github.com/GitBolt/solathon/blob/master/CHANGELOG.md)

Run unit tests and live on-chain integration tests (requires local `solana-test-validator` / Solana CLI):

```bash
poetry run pytest -m "not live"
SOLATHON_RUN_LIVE_TESTS=1 poetry run pytest -m live tests/test_live_validator.py -v
SOLATHON_RUN_DEVNET_TESTS=1 poetry run pytest -m live tests/test_live_devnet.py -v
```
