# Changelog

All notable changes to Solathon are documented here. This project follows [Semantic Versioning](https://semver.org/).

## [3.1.0] - 2026-12-27

3.1 adds one-call helpers, seed phrases, an Anchor IDL client, a transaction decoder, message signing, x402 payments and tools for AI agents. It also fixes a long list of bugs found by reviewing every module against the Rust and TypeScript implementations and against real mainnet blocks.

### Added

- **One-call helpers on `Client` and `AsyncClient`**: `transfer_sol`, `transfer_token`, `send_instructions`, `create_token`, `mint_tokens`, `get_sol_balance`, `get_token_balance`, `get_token_balances` and `airdrop`. A send fetches the blockhash, simulates to size the compute-unit limit, optionally adds a priority fee, signs once, sends, and rebroadcasts the same bytes until confirmed or expired. Amounts are keyword-only (`sol=`/`lamports=`, `amount=`/`base_units=`).
- **Errors that say what happened**: `SimulationError` (not sent), `TransactionFailedError` (failed on chain), `TransactionExpiredError` (blockhash expired, no record), `TransactionOutcomeUnknownError` (sent, unconfirmed), all under `TransactionStatusError` and `RPCRequestError`, all importable from `solathon`.
- **Seed phrases** (`solathon.mnemonic`): BIP-39 generation and validation, SLIP-0010 derivation, `Keypair.from_mnemonic` (same addresses as Phantom, Solflare and `solana-keygen`), `Keypair.from_seed_phrase_and_passphrase`, `Keypair.from_env`, `Keypair.from_bytes`.
- **Anchor IDL client** (`solathon.anchor.Program`): build instructions from an IDL with accounts and PDAs resolved, decode accounts, instructions, events and errors, fetch IDLs from chain, and represent nested `option<option<T>>` values losslessly with `Some`. Reads both the legacy and the Anchor 0.30+ IDL formats.
- **Transaction decoder** (`solathon.decode`): `decode_transaction` and `decode_instruction` for System, SPL Token, Token-2022, Associated Token, Stake, Address Lookup Table, Compute Budget and Memo, with a readable `summary()` and balance changes.
- **Off-chain messages and Sign In With Solana** (`solathon.offchain`): sign and verify messages compatible with the Solana CLI and wallets, build and verify sign-in requests.
- **x402 payments** (`solathon.x402`): pay for HTTP resources (`pay_and_fetch`), build payment requirements, verify payment transactions, facilitator clients. x402 v1 and v2, the `exact` scheme on Solana.
- **Tools for AI agents** (`solathon.agent.SolanaToolkit`): described tools with JSON Schema for function calling, read-only by default, with per-transfer and total SOL limits, a fee-and-rent SOL cap (`max_fee_and_rent_sol`), per-mint token limits, a transaction cap, a mainnet switch, a recipient allowlist and an approval callback.
- **MCP server**: `pip install "solathon[mcp]"` then `solathon-mcp` (including `SOLATHON_MAX_FEE_AND_RENT_SOL`).
- **Token-2022**: builders for the remaining extensions (group, group member, scaled UI amount, pausable, permissioned burn and others), typed parsers and `TokenMint` properties for every fixed-layout extension, epoch-aware and inverse transfer-fee maths, interest-bearing and scaled UI amount conversions.
- **Stake**: the remaining instructions (checked variants, seeds, lockup, move stake, delinquent deactivation), `parse_stake_state`, `create_split_stake_account`.
- **Borsh**: enums, fixed arrays, maps, sets and 256-bit integers.
- **RPC**: DAS methods (`get_asset`, `get_assets_by_owner`, `search_assets`, `get_asset_proof`), Alpenglow methods (`get_ag_genesis_cert`, `get_vat_active_set_rank_map`), new optional parameters across existing methods, object parameters in `build_and_send_request`, hints when a node no longer serves a method.
- **System**: `transfer_many`, `create_nonce_account_with_seed`.
- **Docs for AI tools**: `llms.txt`, `llms-full.txt`, a Markdown copy of every page, a usage guide shipped in the wheel (`solathon/.agents/skills/solathon/SKILL.md`), `context7.json`.
- Top-level exports for the names people reach for first (`Instruction`, `AccountMeta`, `transfer`, `create_memo`, `RPCRequestError`, `decode_transaction`, `generate_mnemonic`, and others), and a hint when a name from another library is used (`solathon.Pubkey`).

### Changed

- **Transaction version 1 is supported by default.** v1 (SIMD-0385) is live on mainnet, where blocks now contain v1 transactions. `get_block`, `get_transaction`, `block_subscribe` and Solana Pay validation now default `max_supported_transaction_version` to 1; with 0, recent mainnet blocks fail to load.
- **`send_and_confirm_transaction` is stricter about ambiguity.** It tracks the signature it computed itself rather than the one the node returns, validates all arguments before sending, keeps confirming after a lost or garbled send response, reports an on-chain failure only once it has reached the requested commitment, and no longer words an expiry as proof that nothing landed. It raises `TransactionStatusError` (which carries `.signature`). Passing `last_valid_block_height` together with a transaction that has no blockhash yet is now a `ValueError`.
- **A signature status must say how far it got.** A status without `confirmationStatus` or an explicit `confirmations` field is no longer treated as finalized.
- **WebSocket connection drops raise `RPCRequestError`** on pending calls and open subscriptions instead of hanging. The client reconnects on the next subscribe.
- **`Keypair.public_key`, `private_key` and `key_pair` are read-only.**
- **Strict parsing rejects more malformed input**: transactions with no fee payer, duplicate signer keys, oversized messages, conflicting lookup tables, Token-2022 TLV data of the wrong type, Borsh values out of range. Integers are no longer accepted where bytes are expected (`Signature(64)`, `entropy_to_mnemonic(16)`).
- **Only a documented refusal ends tracking of a sent transaction.** A first-attempt reply with a preflight, signature, node-health or malformed-request code means "not sent". Internal errors, unknown codes, `AlreadyProcessed` and any error that answers a resent request leave the outcome open, and the signature keeps being tracked.
- **Expiry is judged at the finalized block height** in `confirm_transaction` and `send_and_confirm_transaction`, whatever commitment is being waited for. A malformed `getSignatureStatuses` reply is a failed poll, never "signature unknown".
- **`send_and_confirm_transaction` rejects `last_valid_block_height` for a durable-nonce transaction**, which does not expire by height. Pass a timeout instead.
- **x402 Token-2022 verification requires `mint=`**: `verify_payment_transaction(..., mint=...)` requires a parsed `TokenMint` for Token-2022 mints so transfer-fee and other unsupported extensions and decimals are checked, and `settle` verifies that successful settlement receipts match the offer's network, amount, and a valid non-zero signature.
- **Decoded transactions distinguish unknown execution status**: `DecodedTransaction.succeeded` is `True` only when `meta["err"]` is explicitly `None`, `False` when an error is present, and `None` when `meta["err"]` is absent (rendered as `"Status: unknown"` in `summary()`).
- `requestAirdrop` is never retried automatically.
- `httpx` up to 0.29 and `websockets` up to 17 are accepted.
- The package description no longer says "blazing-fast" or "feature-complete".

### Fixed

- **Signing and wire format**: real v1 transactions failed to parse; partial serialization, duplicate signers, stale required signers and mutated messages could yield bytes whose signatures did not verify; forged cosignatures could be trusted; `populate` raised `IndexError`; `PublicKey` and `Signature` hashes changed across pickling; `sol_to_lamport` and `lamport_to_sol` lost precision; oversized base58 input could stall decoding. Every transaction in several recent mainnet blocks (legacy, v0 and v1) now parses, re-serializes byte for byte and verifies.
- **RPC**: `KeyError` on `jsonParsed` headers; simulation left a placeholder blockhash on the transaction; batch requests could exceed body limits or hide per-item errors; optional response fields raised; `Retry-After` dates were ignored; a resent transaction that had already landed was reported as failed; closed clients could not be reused; request ids were not thread-safe; confirmation could miss a transaction that landed at the expiry boundary.
- **WebSockets**: subscriptions lost on reconnect, unsubscribes racing notifications, and several hang conditions.
- **Tokens**: wrong sizes for several Token-2022 extensions; account sizes that collided with the multisig length; a multisig could be parsed as a token account; TLV entries decoded as the wrong extension; `token_amount_to_base_units` accepted out-of-range values.
- **Stake**: lockup values out of range were encoded silently.
- **Solana Pay**: validation failed when the recipient's token account was created in the same transaction; deeply nested input raised `RecursionError`.
- **x402**: static message checks now require writable source and destination token accounts and matching `extra.decimals`; wire parsing enforces payload size bounds and rejects duplicate JSON keys and non-finite floats before signing.
- **Anchor**: fixed unbounded zero-width and nested fixed-array allocation (`ValueError`), strict `bool` validation for IDL privilege flags, `ValueError` for malformed IDL shapes, `Vec<u8>` PDA argument seed encoding, and `Some` round-tripping for nested `option<option<T>>`.
- **Transaction decoder**: recursive `is_known` across token `batch` children, accurate `close_account` warnings covering all lamports including wrapped SOL, classic SPL vs Token-2022 `initialize_immutable_owner` summaries, conflict errors when `loaded_addresses` disagrees with `meta["loadedAddresses"]`, and strict validation of transaction JSON, signatures, inner instruction indexes, and balance entries.
- **Off-chain / SIWS**: `SignInInput`, `create_sign_in_message`, `parse_sign_in_message`, and `verify_sign_in` reject CR and Unicode line/paragraph separators, ambiguous field-like statements, and non-round-tripping empty optional fields.
- **Agents & MCP**: `SolanaToolkit.call` and `solathon-mcp` (both MCP 1.x and 2.x) enforce strict JSON schemas (`additionalProperties: False`) and reject unknown, missing, or mistyped arguments instead of silently dropping or coercing them.

### Security

- `Keypair.from_env`, mnemonic and derivation-path errors never include the secret or the input.
- Seed-phrase helpers reject integer entropy and seeds, which previously produced an all-zero, publicly known key.
- Token helpers refuse destinations that would strand funds: token accounts of the other token program, mints and multisigs, off-curve addresses (unless allowed), and associated token accounts whose owner was reassigned.

- Token helpers add the idempotent create instruction for an existing classic associated token account, so the Associated Token Program re-checks its owner and mint in the same transaction as the transfer or mint.
- Agent tools: limits hold under concurrent calls; `max_fee_and_rent_sol` (defaulting to `max_sol_total`) accounts for transaction fees and account-creation rent; `mint_tokens` only works for mints the operator listed or the agent created; `allowed_recipients` verifies on-chain token-account controllers and `ImmutableOwner` status; approval requires exactly `True`; the cluster is checked before every transaction; error text given to a model never contains the RPC URL or an exception's own message.
- Anchor `parse_error` ignores `Program log:`, `Program data:`, and `Program return:` lines so arbitrary logged text cannot spoof another program's failure.

### Known limitations

- Decoding of confidential-transfer instructions and encrypted account state is not implemented.
- `solathon.x402` has been verified against the reference implementation and a local validator, not yet settled through a public facilitator.
- Anchor: PDA seeds that live inside another account's data are not fetched automatically; pass that account explicitly.

## [3.0.0] - 2026-12-09

Solathon 3.0 is a ground-up pure-Python performance and feature overhaul that removes the `solders` Rust dependency and `base58` dependency while adding WebSocket PubSub, full SPL Token & Token-2022 Extensions, Address Lookup Table Program, Native Stake Program, and Borsh/Anchor support.

### Added

- **100% Pure-Python Core Engine**:
  - Ultra-fast Base58 codec (`solathon.core.base58`) using base-58² lookup tables (>2× faster than `base58`).
  - Pure-Python Ed25519 binary Jacobi symbol curve validator (`solathon.core.ed25519`) matching `curve25519-dalek` identically (~35 µs/call) + SHA-256 state-cloning PDA derivation.
  - Pure-Python `PublicKey`, `Signature`, `Keypair`, `Message`, `MessageV0`, `MessageV1` (SIMD-0385), `TransactionConfig`, `AddressLookupTableAccount`, `AddressLookupTableState`, `Transaction`, and `VersionedTransaction`.
  - `__slots__` added across all core models and JSON-RPC response classes.
- **Multiplexed WebSocket PubSub Client (`AsyncWebSocketClient`, `Subscription`)**:
  - Single-connection multiplexed support for `accountSubscribe`, `blockSubscribe`, `logsSubscribe`, `programSubscribe`, `rootSubscribe`, `signatureSubscribe`, `slotSubscribe`, `slotsUpdatesSubscribe`, `voteSubscribe`, and instant `confirm_signature()`.
- **Native Programs (`solathon.programs`)**:
  - Complete Address Lookup Table (ALT) Program (`derive_lookup_table_address`, `create_lookup_table`, `extend_lookup_table`, `freeze_lookup_table`, `deactivate_lookup_table`, `close_lookup_table`).
  - Complete Native Stake Program (`create_stake_account`, `initialize_stake`, `authorize_stake`, `delegate_stake`, `split_stake`, `withdraw_stake`, `deactivate_stake`, `merge_stake`).
  - Durable Nonce helpers (`create_nonce_account`, `NonceAccount.from_account_data`).
- **Complete SPL Token & Token-2022 Extensions (`solathon.token`)**:
  - Full core SPL Token builders (`initialize_mint`, `initialize_mint2`, `initialize_account*`, `initialize_multisig`, `transfer`, `approve*`, `revoke`, `set_authority`, `mint_to*`, `burn*`, `close_account`, `freeze_account`, `thaw_account`, `sync_native`, `recover_nested_associated_token_account`).
  - Token-2022 space calculators (`get_mint_len`, `get_account_len`) and extension builders & decoders for `TransferFeeConfig`, `MetadataPointer`, native `TokenMetadata`, `MintCloseAuthority`, `DefaultAccountState`, `ImmutableOwner`, `MemoTransfer`, `NonTransferable`, `PermanentDelegate`, `InterestBearing`, `CpiGuard`, `TransferHook`, and `Pausable`.
- **Borsh & Anchor (`solathon.borsh`)**:
  - Pure-Python `BorshWriter`, `BorshReader`, `anchor_instruction_discriminator`, `anchor_account_discriminator`, `anchor_event_discriminator`, and `spl_discriminator`.
- **High-Level RPC & Transport Upgrades**:
  - Tuned `httpx` connection pooling, compact JSON encoding, optional HTTP/2 (`solathon[http2]`), configurable `max_retries` + exponential backoff with `Retry-After` handling, `AccountInfo.decoded_data`.
  - New symmetric helpers on `Client` and `AsyncClient`: `is_connected()`, `get_multiple_accounts_batched()`, `get_address_lookup_table()`, `get_nonce_account()`, `get_token_mint()`, `get_token_account()`, `estimate_compute_units()`, and `estimate_priority_fee()`.
- **Real On-Chain Integration Tests & Benchmarks**:
  - Live `solana-test-validator` suite (`tests/test_live_validator.py`), live Devnet + Solana CLI cross-verification suite (`tests/test_live_devnet.py`), and reproducible benchmarks (`example/benchmark.py`).

### Changed

- Removed `solders` and `base58` dependencies completely (zero Rust bindings).
- `CompiledInstruction.data` stores raw wire `bytes` directly instead of redundant Base58 encoding/decoding.
- Legacy transaction build + sign + serialize is **7.2× faster** than Solathon 2.0 (~277 µs vs 2,001 µs).
- Overhauled Nextra documentation site with modern Solana-inspired styling, full SEO (sitemap, robots.txt, JSON-LD, canonical OpenGraph/Twitter tags), and new guides for WebSockets, Programs, Token-2022, Borsh, and Performance.

## [2.0.0] - 2026-09-04

This is a substantial modernization release. See [MIGRATION.md](MIGRATION.md) for application-level upgrade guidance.

### Added

- Canonical `solders` interoperability and native validation/serialization for core Solana key, message, signature, and transaction operations.
- `MessageV0`, `VersionedTransaction`, Address Lookup Table compilation, ALT account-data decoding, partial signing, and round-trip parsing.
- Experimental `MessageV1` and inline `TransactionConfig` support for local Agave 4.2 testing. Public clusters do not yet accept v1.
- Block-height-aware `confirm_transaction()` and `send_and_confirm_transaction()` on both sync and async clients.
- Durable-nonce-aware confirmation that requires a finite timeout instead of applying an unrelated recent-blockhash expiry height.
- Typed `NonceInformation` construction that places the required nonce-advance instruction first.
- Ordered JSON-RPC batching, injectable `httpx` transports, configurable timeouts, and deterministic sync/async context management.
- Current RPC configuration fields, including data slices, minimum context slots, binary encodings, loaded-address response data, and explicit transaction-version gates.
- Program-aware SPL Token and Token-2022 ATA derivation, idempotent ATA creation, checked-transfer construction, exact amount conversion, base account/mint parsers, and opaque TLV extension records.
- Solana Pay creation and economic validation for native SOL, classic SPL Token, and basic Token-2022 transfers.
- A batched `get_all_token_accounts_by_owner()` helper that queries both token programs.
- Current System Program instructions for nonce upgrades and prefunded account creation, plus complete seeded and durable-nonce builders.
- Typed package marker (`py.typed`) and Python 3.11–3.14 test targets.
- Structured `RPCRequestError` diagnostics with RPC code, data, error, and response fields.

### Changed

- Python 3.11 is now the minimum supported runtime.
- `solders` is now a required dependency.
- QR generation moved behind the optional `solathon[qr]` extra; normal imports stay free of Pillow and qrcode startup cost.
- `PublicKey` is immutable, integer construction is a full 256-bit big-endian conversion, and PDA/seed derivation delegates to canonical native primitives.
- `Keypair` consistently uses Ed25519 material and validates the public half of 64-byte keypairs.
- Private-key string and repr output is redacted; secret export now requires an explicit bytes or base58 operation.
- Legacy transaction compilation now derives canonical account order and signer metadata, binds signatures to signer keys, and applies Solana's packet-size rules.
- Sync and async clients now share the same public method names and parameter shapes.
- Raw transaction submission and simulation use base64 consistently.
- Simulations with `sig_verify=False` can serialize intentionally unsigned transactions without weakening signed submissions.
- SOL and token amount conversion rejects fractional base units, non-finite numbers, negative values, and unsigned 64-bit overflow instead of truncating.
- Solana Pay amounts are encoded as fixed-point decimal text and parsed as `Decimal`; recipients and references are typed as `PublicKey` values, with ordered multiple references retained.
- Solana Pay transaction-request endpoints must use absolute HTTPS URLs, and returned transactions are size-, format-, signer-, and signature-validated; requests that expect any signer other than the requested account are rejected.
- Root-package and Solana Pay exports are loaded lazily.

### Fixed

- Fee-payer placement, duplicate account merging, readonly counts, required-signature counts, empty instruction handling, and partial-signature behavior in legacy transactions.
- Transaction deserialization and signature verification against the exact serialized message.
- Async token-owner queries that previously referenced an undefined commitment variable.
- Recursive JSON-RPC serialization of nested public keys and bytes, correct empty parameter arrays, response-envelope preservation, and stable batch ordering.
- Block and transaction response parsing for null values, binary encodings, inner instructions, loaded addresses, return data, and v1 `transactionConfig` metadata.
- Solana Pay URL escaping, zero amounts, decimal precision, transaction-response base64 decoding, signer checks, reference pagination, memo placement, and native-transfer validation.
- Solana Pay transaction fetches use an isolated HTTP transport so RPC-provider credentials and cookies cannot leak to a merchant origin.
- The transfer example is dry-run by default and prints an unsigned wire template, avoiding accidental secret generation or transaction submission during exploration.
- Classic Associated Token Account creation uses its legacy empty instruction data and Rent sysvar account; idempotent creation uses the modern six-account variant.
- Alternate `getBlock` transaction detail shapes pass through intact instead of being forced through the full-transaction response model.
- QR rendering without global working-directory changes or leaked image resources.

### Compatibility notes

- RPC transaction readers default to `max_supported_transaction_version=0`. Set `1` only in consumers intentionally prepared for experimental v1 responses.
- V1 requires positive compute-unit and loaded-account-data limits in `TransactionConfig`; its priority fee is total lamports. Compute Budget instructions are rejected for v1 because the runtime treats them as no-ops.
- Generic Token-2022 transfers reject transfer-fee, transfer-hook, non-transferable, and unknown future extensions when their semantics cannot be applied safely. Specialized extension instruction construction is not included yet.
- Solana Pay Token-2022 creation fails closed for transfer-fee, transfer-hook, transformed-UI-amount, non-transferable, paused, and unknown extensions; required incoming memos are honored when supplied.

## [1.2.0]

- Last 1.x release. Supported the core JSON-RPC clients, legacy transactions, System and Compute Budget instructions, and initial Solana Pay helpers.

[2.0.0]: https://github.com/GitBolt/solathon/compare/v1.2.0...master
[1.2.0]: https://github.com/GitBolt/solathon/releases/tag/v1.2.0
