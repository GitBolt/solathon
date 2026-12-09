# Changelog

All notable changes to Solathon are documented here. This project follows [Semantic Versioning](https://semver.org/).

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
