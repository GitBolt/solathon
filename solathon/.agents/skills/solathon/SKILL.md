---
name: solathon
description: Use the solathon Python package to work with the Solana blockchain. Read balances, send SOL and SPL tokens, create tokens, build and decode transactions, call Anchor programs, subscribe over WebSockets, and expose Solana tools to an LLM. Use whenever Python code imports solathon or needs to talk to Solana.
---

# Solathon

Solathon is a Python SDK for Solana. This file ships inside the package so it
always matches the installed version. Full docs: https://solathon.vercel.app
(plain text: https://solathon.vercel.app/llms.txt).

## Start here

```python
from solathon import Client, Keypair

wallet = Keypair.from_env(
    "SOLANA_PRIVATE_KEY"
)  # base58, JSON array, or keypair file path
with Client("https://api.devnet.solana.com") as client:
    balance = client.get_sol_balance(wallet.public_key)  # Decimal, in SOL
    signature = client.transfer_sol(wallet, recipient, sol="0.01")
    client.transfer_token(
        wallet, recipient, mint, amount="2.5"
    )  # creates the recipient's token account
    token = client.create_token(wallet, decimals=6, name="Example", symbol="EXM")
    client.mint_tokens(wallet, token.mint, amount="1000")
```

`AsyncClient` has the same methods; use `async with` and `await`.

## Rules that prevent the common mistakes

- The address type is `PublicKey` (not `Pubkey`). Every function that takes an
  address also accepts a base58 `str`.
- A keypair's address is `keypair.public_key`. `Keypair()` makes a new random
  key; load existing ones with `Keypair.from_env`, `Keypair.from_file`,
  `Keypair.from_mnemonic(phrase)` or `Keypair.from_private_key(base58)`.
- Amounts: pass exactly one of `sol=` (decimal SOL, use a string such as
  `"0.01"`) or `lamports=` (integer; 1 SOL = 1_000_000_000 lamports). For
  tokens pass `amount=` (whole tokens) or `base_units=` (raw integer).
  Never do float arithmetic on amounts.
- To send instructions use `client.send_instructions(instructions, signers)`.
  It fetches the blockhash, sets the compute-unit limit, signs, sends and
  confirms. Do not hand-roll a blockhash/sign/send/poll loop.
- One helper call signs exactly one transaction and can pay at most once. Do
  not wrap it in a retry loop that calls it again on error without checking:
  - `SimulationError`: would fail, was not sent. Fix the cause.
  - `TransactionFailedError`: included in a block and failed (fee charged).
  - `TransactionExpiredError`: blockhash expired, node has no record of it.
  - `TransactionOutcomeUnknownError`: sent but unconfirmed. Look up
    `error.signature` with `client.get_signature_statuses([signature],
    search_transaction_history=True)` before sending again.
  All are importable from `solathon` and subclass `RPCRequestError`.
- Balance helpers read at `confirmed`. Raw RPC methods such as `get_balance`
  use the node default (`finalized`) unless you pass `commitment="confirmed"`,
  so a balance read straight after a transfer can look stale.
- `client.airdrop(...)` only works on devnet, testnet and local validators,
  and the public devnet faucet often refuses. Fall back to
  https://faucet.solana.com or a local `solana-test-validator`.
- Public RPC endpoints are rate limited. Pass `max_retries=3` to `Client` for
  backoff, and use a provider URL for production.
- Listing all of a wallet's tokens (`get_token_balances`) needs an RPC
  provider; plain validators on Agave 5.0+ no longer serve that method.

## Where things live

| Need | Import |
| --- | --- |
| Clients, keys, transactions, helpers, errors | `from solathon import ...` |
| System instructions (`transfer`, `create_account`, nonces, memo) | `solathon.core.instructions` |
| Compute budget and priority fees | `solathon.core.compute_budget` |
| SPL Token and Token-2022 | `solathon.token` |
| Stake and address lookup tables | `solathon.programs` |
| Anchor programs from an IDL | `solathon.anchor.Program` |
| Explain a transaction | `solathon.decode.decode_transaction` |
| Seed phrases | `solathon.mnemonic`, `Keypair.from_mnemonic` |
| Sign and verify messages, Sign In With Solana | `solathon.offchain` |
| Solana Pay | `solathon.solana_pay` |
| x402 HTTP payments | `solathon.x402` |
| WebSocket subscriptions | `solathon.AsyncWebSocketClient` |
| Tools for an LLM agent, MCP server | `solathon.agent.SolanaToolkit`, `solathon-mcp` |
| Borsh encoding | `solathon.borsh` |

Every `get_*` method on the clients maps to the JSON-RPC method of the same
name (`get_account_info` is `getAccountInfo`). Any other method can be called
with `client.build_and_send_request("methodName", [params])`.

## Recipes

Custom instructions:

```python
from solathon import create_memo, transfer

client.send_instructions(
    [
        transfer(wallet.public_key, recipient, 10_000),
        create_memo("note", [wallet.public_key]),
    ],
    [wallet],
    priority_fee="auto",
)
```

Anchor program:

```python
from solathon.anchor import Program, Some

program = Program.fetch(client, program_id)  # or Program("idl.json")
ix = program.instruction(
    "deposit", {"amount": 5}, {"vault": vault, "user": wallet.public_key}
)
client.send_instructions([ix], [wallet])
account = program.fetch_account(client, "Vault", vault)
# Nested option<option<T>> values use Some(value) / Some(None) / None
```

Explain a transaction:

```python
from solathon import decode_transaction

raw = client.build_and_send_request(
    "getTransaction",
    [signature, {"encoding": "base64", "maxSupportedTransactionVersion": 1}],
)
print(decode_transaction(raw).summary())
```

Give an LLM Solana tools (read-only unless `allow_transactions=True`;
`max_fee_and_rent_sol` defaults to `max_sol_total`):

```python
from solathon.agent import SolanaToolkit

toolkit = SolanaToolkit(client, wallet)
tools = toolkit.anthropic_tools()  # or toolkit.openai_tools()
result = toolkit.run(tool_name, tool_arguments)  # JSON string, errors included
```

Verify an x402 payment on the server (pass `mint=` for Token-2022 mints):

```python
from solathon.x402 import PaymentPayload, verify_payment_transaction

payment = PaymentPayload.from_headers(request_headers)
mint = client.get_token_mint(
    offer.asset, commitment="confirmed"
)  # required for Token-2022
verified = verify_payment_transaction(payment, offer, mint=mint)
```

## When something is unclear

Read the docstring: `help(Client.transfer_token)`. Every public function has
one with arguments, return value and an example. Do not guess parameter names.
