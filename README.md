<p align="center">
  <img alt="Solathon logo" src="https://solathon.vercel.app/solathon.svg" width="120">
</p>

<h1 align="center">Solathon</h1>

<p align="center">
  <strong>A Python SDK for Solana.</strong> One <code>pip install</code>, no Rust toolchain, sync and async clients,
  and one-call helpers for the things people actually do: send SOL, send tokens, create a token, read balances.
</p>

<p align="center">
  <a href="https://pypi.org/project/solathon/"><img src="https://badge.fury.io/py/solathon.svg" alt="PyPI version"></a>
  <a href="https://github.com/GitBolt/solathon/actions/workflows/tests.yml"><img src="https://github.com/GitBolt/solathon/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
  <a href="https://solathon.vercel.app"><img src="https://img.shields.io/badge/docs-solathon.vercel.app-7c3aed" alt="Documentation"></a>
  <a href="https://github.com/GitBolt/solathon/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-yellow.svg" alt="MIT License"></a>
</p>

<!-- mcp-name: io.github.GitBolt/solathon -->

```bash
pip install solathon
```

Python 3.11 or newer. The wheel is `py3-none-any` and depends on `httpx`, `pynacl` and `websockets`.

## Send SOL, send a token, read a balance

```python
from solathon import Client, Keypair

# or Keypair.from_file("~/.config/solana/id.json")
wallet = Keypair.from_env("SOLANA_PRIVATE_KEY")

with Client("https://api.devnet.solana.com") as client:
    print(client.get_sol_balance(wallet.public_key))  # 1.500000000 (a Decimal)

    signature = client.transfer_sol(
        wallet,
        "B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai",
        sol="0.01",
        memo="thanks",
    )

    usdc = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"  # devnet USDC
    client.transfer_token(
        wallet, "B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai", usdc, amount="2.5"
    )
    print(client.get_token_balance(wallet.public_key, usdc).ui_amount)
```

Each call fetches a blockhash, simulates to set the compute-unit limit, signs once, sends, and rebroadcasts the same signed bytes until the transaction is confirmed or its blockhash expires. Because it never signs a second transaction, one call can pay at most once.

`AsyncClient` has the same methods with `await`:

```python
import asyncio
from solathon import AsyncClient, Keypair


async def main() -> None:
    wallet = Keypair.from_env("SOLANA_PRIVATE_KEY")
    async with AsyncClient("https://api.devnet.solana.com") as client:
        print(await client.get_sol_balance(wallet.public_key))


asyncio.run(main())
```

## What is included

| Area | What you get |
| --- | --- |
| **One-call helpers** | `transfer_sol`, `transfer_token`, `send_instructions`, `create_token`, `mint_tokens`, `get_sol_balance`, `get_token_balance`, `get_token_balances`, `airdrop` |
| **RPC** | `Client` and `AsyncClient` covering the Solana JSON-RPC API, batching, retries with backoff, optional HTTP/2, DAS methods (`get_asset`, `search_assets`) |
| **WebSockets** | `AsyncWebSocketClient`: account, logs, program, signature, slot, block and root subscriptions over one socket |
| **Wallets** | `Keypair.from_mnemonic` (BIP-39, same addresses as Phantom, Solflare and the Solana CLI), `from_env`, `from_file`, `generate_mnemonic` |
| **Transactions** | Legacy, v0 with address lookup tables, v1 (SIMD-0385, live on mainnet), durable nonces, compute budget and priority fees |
| **Tokens** | SPL Token and Token-2022: instructions, account parsers, transfer fees, metadata and the other extensions |
| **Anchor** | `solathon.anchor.Program`: call any Anchor program from its IDL (old and new IDL formats), with accounts and PDAs resolved for you |
| **Decoding** | `decode_transaction(...).summary()` turns a transaction into readable text and balance changes |
| **Messages** | Off-chain message signing and Sign In With Solana (`solathon.offchain`) |
| **Payments** | Solana Pay (`solathon.solana_pay`) and x402 HTTP payments (`solathon.x402`) |
| **Programs** | System, stake, address lookup table, memo, compute budget; Borsh reader and writer |
| **AI agents** | `SolanaToolkit` tool definitions for function calling, an MCP server (`solathon-mcp`), `llms.txt` docs |

Full documentation: **[solathon.vercel.app](https://solathon.vercel.app)**

## Create a token

```python
token = client.create_token(wallet, decimals=6, name="Example Coin", symbol="EXM")
client.mint_tokens(wallet, token.mint, amount="1000")
print(token.mint, client.get_token_balance(wallet.public_key, token.mint).ui_amount)
```

Rent, account size and instruction order are handled for you. With a name and symbol the token is a Token-2022 mint that stores its metadata on chain; without them it is a classic SPL token.

## Errors tell you what happened and whether retrying is safe

```python
from solathon import (
    SimulationError,
    TransactionExpiredError,
    TransactionFailedError,
    TransactionOutcomeUnknownError,
)

try:
    signature = client.transfer_sol(wallet, recipient, sol="0.01")
except SimulationError as error:
    print("Would fail, so it was not sent:", error.err, error.logs[-3:])
except TransactionFailedError as error:
    print("Included in a block but failed:", error.signature, error.err)
except TransactionExpiredError as error:
    print("Blockhash expired with no record of it:", error.signature)
except TransactionOutcomeUnknownError as error:
    print("Sent but not confirmed. Check this before sending again:", error.signature)
```

Argument mistakes (`ValueError`, `TypeError`) are raised before anything is signed, with a message that says what to pass instead.

## Restore a wallet from a seed phrase

```python
from solathon import Keypair, generate_mnemonic

phrase = generate_mnemonic()  # 12 words; pass 24 for a longer phrase
wallet = Keypair.from_mnemonic(
    phrase
)  # m/44'/501'/0'/0', what Phantom and Solflare use
second = Keypair.from_mnemonic(phrase, account=1)  # the wallet's second account
```

## Call an Anchor program from its IDL

```python
from solathon.anchor import Program

program = Program.fetch(
    client, "<program id>"
)  # or Program("target/idl/my_program.json")
instruction = program.instruction(
    "deposit",
    {"amount": 1_000_000},
    {"vault": vault_address, "depositor": wallet.public_key},
)
client.send_instructions([instruction], [wallet])

vault = program.fetch_account(client, "Vault", vault_address)
```

Accounts with a fixed address and PDAs whose seeds are known from the arguments and the accounts you pass are filled in for you. Program errors are decoded with `program.parse_error(error)`.

## Explain a transaction

```python
from solathon import decode_transaction

raw = client.build_and_send_request(
    "getTransaction",
    [signature, {"encoding": "base64", "maxSupportedTransactionVersion": 1}],
)
print(decode_transaction(raw).summary())
```

```text
Legacy transaction
Fee payer: EqscjbZFTYAQGwYNVW7DXHhTzchxSukNpRkQx12yPEpf
Signers: EqscjbZFTYAQGwYNVW7DXHhTzchxSukNpRkQx12yPEpf
Status: succeeded
Fee charged: 0.000005 SOL
Compute budget: limit 19280 units
Instructions:
1. [compute-budget] Set the compute unit limit to 19280
2. [system] Transfer 0.01 SOL from Eqsc...PEpf to B3Bh...44ai
3. [memo] Memo: "thanks"
Balance changes:
- EqscjbZFTYAQGwYNVW7DXHhTzchxSukNpRkQx12yPEpf: -0.010005 SOL
- B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai: +0.01 SOL
```

## Using Solathon from an AI agent

**Tool definitions for function calling.** `SolanaToolkit` gives a model a set of described Solana tools and runs the calls it makes. It is read-only unless you give it a wallet and switch transactions on, and then every transfer is checked against limits you set before anything is signed.

```python
from solathon import Client, Keypair
from solathon.agent import SolanaToolkit

toolkit = SolanaToolkit(
    Client("https://api.devnet.solana.com"),
    Keypair.from_env("SOLANA_PRIVATE_KEY"),
    allow_transactions=True,  # off by default
    max_sol_per_transfer="0.05",
    max_sol_total="0.5",
)

tools = toolkit.anthropic_tools()  # or toolkit.openai_tools()
result = toolkit.run(
    "transfer_sol", {"recipient": "B3Bh...A44ai", "amount_sol": "0.01"}
)  # JSON string
```

Mainnet transactions need `allow_mainnet=True`, tokens can only be sent for mints you list in `token_limits`, and `approve=` takes a callback if a person should confirm each transaction.

**MCP server.** The same tools over the Model Context Protocol, for Claude Code, Claude Desktop, Cursor and other MCP clients:

```bash
pip install "solathon[mcp]"
claude mcp add solana -e SOLANA_RPC_URL=devnet -- solathon-mcp
```

It is read-only by default. `solathon-mcp --help-env` lists the settings for a wallet and spending limits.

**Docs for models.** The documentation is published as plain text at [solathon.vercel.app/llms.txt](https://solathon.vercel.app/llms.txt) (index) and [llms-full.txt](https://solathon.vercel.app/llms-full.txt) (everything), and every page is available as Markdown by adding `.md` to its URL. The package also ships a short usage guide for coding agents at `solathon/.agents/skills/solathon/SKILL.md`.

## Coming from solana-py or solders

| You wrote | In Solathon |
| --- | --- |
| `from solders.pubkey import Pubkey` | `from solathon import PublicKey` |
| `from solders.keypair import Keypair`, `kp.pubkey()` | `from solathon import Keypair`, `kp.public_key` (`kp.pubkey()` also works) |
| `from solana.rpc.api import Client` | `from solathon import Client` |
| `from solana.rpc.async_api import AsyncClient` | `from solathon import AsyncClient` |
| `Keypair.from_seed_phrase_and_passphrase(...)` | same name, same result |
| `anchorpy.Program` | `solathon.anchor.Program` (also reads Anchor 0.30+ IDLs) |

Things that differ: amounts are keyword arguments (`sol=` or `lamports=`) so units cannot be mixed up, blockhashes are plain strings, and responses are typed objects or plain values instead of wrapper types. `solders` is written in Rust and is faster at raw signing and serialization; Solathon is plain Python, so it installs anywhere Python and PyNaCl do and can be read and debugged like any other Python code. For most programs the network round trip dominates either way. The full mapping is in the [migration guide](https://solathon.vercel.app/migrate).

## Lower-level building blocks

```python
from solathon import Client, Keypair, Transaction, create_memo, transfer

with Client("https://api.devnet.solana.com") as client:
    transaction = Transaction(
        fee_payer=wallet.public_key,
        signers=[wallet],
        instructions=[
            transfer(wallet.public_key, recipient, 10_000),
            create_memo("hello", [wallet.public_key]),
        ],
    )
    signature = client.send_and_confirm_transaction(transaction, commitment="confirmed")
```

Versioned transactions, lookup tables, Token-2022 extensions, stake, Borsh, WebSocket subscriptions, Solana Pay and x402 each have a page in the [documentation](https://solathon.vercel.app) and a runnable script in [`example/`](https://github.com/GitBolt/solathon/tree/master/example).

## Optional extras

```bash
pip install "solathon[mcp]"     # MCP server (solathon-mcp)
pip install "solathon[http2]"   # HTTP/2 for the RPC clients
pip install "solathon[qr]"      # Solana Pay QR codes
```

## Development

```bash
poetry install --with dev --all-extras
poetry run pytest -m "not live"
SOLATHON_RUN_LIVE_TESTS=1 poetry run pytest -m live tests/test_live_validator.py   # needs solana-test-validator
```

- Changelog: [CHANGELOG.md](https://github.com/GitBolt/solathon/blob/master/CHANGELOG.md)
- Upgrading from 2.x: [MIGRATION.md](https://github.com/GitBolt/solathon/blob/master/MIGRATION.md)
- Issues: [github.com/GitBolt/solathon/issues](https://github.com/GitBolt/solathon/issues)

MIT licensed.
