"""Solathon: a Python SDK for Solana. Pure Python package, no Rust toolchain.

Quick start::

    from solathon import Client, Keypair

    wallet = Keypair.from_env("SOLANA_PRIVATE_KEY")  # or Keypair.from_file(path)
    with Client("https://api.devnet.solana.com") as client:
        print(client.get_sol_balance(wallet.public_key))          # Decimal, in SOL
        signature = client.transfer_sol(wallet, "<address>", sol="0.01")
        client.transfer_token(wallet, "<address>", "<mint>", amount="2.5")

Where things are:

* ``Client`` / ``AsyncClient``: JSON-RPC (same methods; the async one is
  awaited). High-level helpers: ``transfer_sol``, ``transfer_token``,
  ``send_instructions``, ``create_token``, ``mint_tokens``,
  ``get_sol_balance``, ``get_token_balance``, ``get_token_balances``,
  ``airdrop``. Every ``get_*`` method maps to the RPC method of that name.
* ``Keypair``, ``PublicKey``, ``Signature``: keys and addresses.
  ``Keypair.from_mnemonic`` restores a wallet from a seed phrase.
* ``Transaction``, ``VersionedTransaction`` (v0 and v1), ``Instruction``,
  ``AccountMeta``: build transactions by hand.
* ``solathon.token``: SPL Token and Token-2022 instructions and parsers.
* ``solathon.programs``: stake and address lookup table programs.
* ``solathon.anchor.Program``: call any Anchor program from its IDL.
* ``solathon.decode``: explain a transaction (``decode_transaction``).
* ``solathon.offchain``: sign and verify messages, Sign In With Solana.
* ``solathon.solana_pay`` and ``solathon.x402``: payments.
* ``solathon.agent.SolanaToolkit``: tools for LLM agents, and an MCP server
  (``solathon-mcp``).
* ``AsyncWebSocketClient``: subscriptions.

Amounts are integer lamports (``lamports=``) or decimal SOL (``sol=``); the
helpers take the unit as a keyword so the two cannot be mixed up. Addresses
are ``PublicKey`` objects or base58 strings. An error reply from the node
raises ``RPCRequestError`` (transaction outcomes raise its subclass
``TransactionStatusError``); connection problems raise ``httpx`` errors.

Documentation: https://solathon.vercel.app (plain-text index for AI tools:
https://solathon.vercel.app/llms.txt)
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "3.1.0"

if TYPE_CHECKING:
    from .actions import (
        CreatedToken,
        SimulationError,
        TokenBalance,
        TransactionExpiredError,
        TransactionFailedError,
        TransactionOutcomeUnknownError,
    )
    from .agent import (
        SolanaToolkit,
        ToolError,
    )
    from .anchor import (
        Program,
    )
    from .async_client import (
        AsyncClient,
    )
    from .borsh import (
        BorshReader,
        BorshWriter,
        anchor_account_discriminator,
        anchor_event_discriminator,
        anchor_instruction_discriminator,
    )
    from .client import (
        Client,
    )
    from .core.compute_budget import (
        COMPUTE_BUDGET_PROGRAM_ID,
        set_compute_unit_limit,
        set_compute_unit_price,
    )
    from .core.http import (
        RPCDecodeError,
    )
    from .core.instructions import (
        MEMO_PROGRAM_ID,
        SYSTEM_PROGRAM_ID,
        AccountMeta,
        Instruction,
        NonceAccount,
        create_account,
        create_memo,
        transfer,
    )
    from .core.rpc import (
        RPCResponseError,
        TransactionStatusError,
    )
    from .decode import (
        DecodedInstruction,
        DecodedTransaction,
        decode_instruction,
        decode_transaction,
    )
    from .keypair import (
        Keypair,
        PrivateKey,
    )
    from .mnemonic import (
        generate_mnemonic,
        is_valid_mnemonic,
        keypair_from_mnemonic,
    )
    from .offchain import (
        SignInInput,
        SignInResult,
        create_sign_in_message,
        sign_offchain_message,
        verify_offchain_message,
        verify_sign_in,
        verify_wallet_signature,
    )
    from .publickey import (
        PublicKey,
    )
    from .signature import (
        Signature,
    )
    from .solana_pay import (
        create_qr,
        create_transfer,
        encode_url,
        fetch_transaction,
        find_reference,
        parse_url,
        validate_transfer,
    )
    from .token import (
        ASSOCIATED_TOKEN_PROGRAM_ID,
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        AuthorityType,
        MetadataPointer,
        TokenAccount,
        TokenExtensionType,
        TokenMetadata,
        TokenMint,
        TransferFeeConfig,
        UnsupportedTokenExtensionError,
        calculate_transfer_fee,
        create_associated_token_account,
        get_associated_token_address,
        mint_to_checked,
        parse_mint,
        parse_token_account,
        token_amount_to_base_units,
        transfer_checked,
    )
    from .transaction import (
        NonceInformation,
        Transaction,
    )
    from .utils import (
        LAMPORT_PER_SOL,
        RPCRequestError,
        lamport_to_sol,
        sol_to_lamport,
    )
    from .versioned import (
        AddressLookupTableAccount,
        AddressLookupTableState,
        MessageAddressTableLookup,
        MessageV0,
        MessageV1,
        TransactionConfig,
        VersionedTransaction,
    )
    from .ws_client import (
        AsyncWebSocketClient,
        Subscription,
    )

_LAZY_EXPORTS = {
    "ASSOCIATED_TOKEN_PROGRAM_ID": ".token",
    "AccountMeta": ".core.instructions",
    "AddressLookupTableAccount": ".versioned",
    "AddressLookupTableState": ".versioned",
    "AsyncClient": ".async_client",
    "AsyncWebSocketClient": ".ws_client",
    "AuthorityType": ".token",
    "BorshReader": ".borsh",
    "BorshWriter": ".borsh",
    "COMPUTE_BUDGET_PROGRAM_ID": ".core.compute_budget",
    "Client": ".client",
    "CreatedToken": ".actions",
    "DecodedInstruction": ".decode",
    "DecodedTransaction": ".decode",
    "Instruction": ".core.instructions",
    "Keypair": ".keypair",
    "LAMPORT_PER_SOL": ".utils",
    "MEMO_PROGRAM_ID": ".core.instructions",
    "MessageAddressTableLookup": ".versioned",
    "MessageV0": ".versioned",
    "MessageV1": ".versioned",
    "MetadataPointer": ".token",
    "NonceAccount": ".core.instructions",
    "NonceInformation": ".transaction",
    "PrivateKey": ".keypair",
    "Program": ".anchor",
    "PublicKey": ".publickey",
    "RPCDecodeError": ".core.http",
    "RPCRequestError": ".utils",
    "RPCResponseError": ".core.rpc",
    "SYSTEM_PROGRAM_ID": ".core.instructions",
    "SignInInput": ".offchain",
    "SignInResult": ".offchain",
    "Signature": ".signature",
    "SimulationError": ".actions",
    "SolanaToolkit": ".agent",
    "Subscription": ".ws_client",
    "TOKEN_2022_PROGRAM_ID": ".token",
    "TOKEN_PROGRAM_ID": ".token",
    "TokenAccount": ".token",
    "TokenBalance": ".actions",
    "TokenExtensionType": ".token",
    "TokenMetadata": ".token",
    "TokenMint": ".token",
    "ToolError": ".agent",
    "Transaction": ".transaction",
    "TransactionConfig": ".versioned",
    "TransactionExpiredError": ".actions",
    "TransactionFailedError": ".actions",
    "TransactionOutcomeUnknownError": ".actions",
    "TransactionStatusError": ".core.rpc",
    "TransferFeeConfig": ".token",
    "UnsupportedTokenExtensionError": ".token",
    "VersionedTransaction": ".versioned",
    "anchor_account_discriminator": ".borsh",
    "anchor_event_discriminator": ".borsh",
    "anchor_instruction_discriminator": ".borsh",
    "calculate_transfer_fee": ".token",
    "create_account": ".core.instructions",
    "create_associated_token_account": ".token",
    "create_memo": ".core.instructions",
    "create_qr": ".solana_pay",
    "create_sign_in_message": ".offchain",
    "create_transfer": ".solana_pay",
    "decode_instruction": ".decode",
    "decode_transaction": ".decode",
    "encode_url": ".solana_pay",
    "fetch_transaction": ".solana_pay",
    "find_reference": ".solana_pay",
    "generate_mnemonic": ".mnemonic",
    "get_associated_token_address": ".token",
    "is_valid_mnemonic": ".mnemonic",
    "keypair_from_mnemonic": ".mnemonic",
    "lamport_to_sol": ".utils",
    "mint_to_checked": ".token",
    "parse_mint": ".token",
    "parse_token_account": ".token",
    "parse_url": ".solana_pay",
    "set_compute_unit_limit": ".core.compute_budget",
    "set_compute_unit_price": ".core.compute_budget",
    "sign_offchain_message": ".offchain",
    "sol_to_lamport": ".utils",
    "token_amount_to_base_units": ".token",
    "transfer": ".core.instructions",
    "transfer_checked": ".token",
    "validate_transfer": ".solana_pay",
    "verify_offchain_message": ".offchain",
    "verify_sign_in": ".offchain",
    "verify_wallet_signature": ".offchain",
}

# Names used by other Solana libraries, so a wrong guess gets a useful answer.
_RENAMED = {
    "Pubkey": "PublicKey",
    "Connection": "Client",
    "SolanaClient": "Client",
    "AsyncSolanaClient": "AsyncClient",
    "Wallet": "Keypair",
    "Account": "Keypair",
    "SystemProgram": "solathon.core.instructions (transfer, create_account, ...)",
    "Message": "solathon.core.message.Message, or MessageV0 for versioned",
    "Hash": "a base58 string (blockhashes are plain str in Solathon)",
    "RPCException": "RPCRequestError",
    "SolanaRpcException": "RPCRequestError",
    "WebSocketClient": "AsyncWebSocketClient",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        hint = _RENAMED.get(name)
        if hint is not None:
            raise AttributeError(
                f"module {__name__!r} has no attribute {name!r}. "
                f"Solathon calls this {hint}."
            )
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_EXPORTS})


__all__ = [
    "ASSOCIATED_TOKEN_PROGRAM_ID",
    "AccountMeta",
    "AddressLookupTableAccount",
    "AddressLookupTableState",
    "AsyncClient",
    "AsyncWebSocketClient",
    "AuthorityType",
    "BorshReader",
    "BorshWriter",
    "COMPUTE_BUDGET_PROGRAM_ID",
    "Client",
    "CreatedToken",
    "DecodedInstruction",
    "DecodedTransaction",
    "Instruction",
    "Keypair",
    "LAMPORT_PER_SOL",
    "MEMO_PROGRAM_ID",
    "MessageAddressTableLookup",
    "MessageV0",
    "MessageV1",
    "MetadataPointer",
    "NonceAccount",
    "NonceInformation",
    "PrivateKey",
    "Program",
    "PublicKey",
    "RPCDecodeError",
    "RPCRequestError",
    "RPCResponseError",
    "SYSTEM_PROGRAM_ID",
    "SignInInput",
    "SignInResult",
    "Signature",
    "SimulationError",
    "SolanaToolkit",
    "Subscription",
    "TOKEN_2022_PROGRAM_ID",
    "TOKEN_PROGRAM_ID",
    "TokenAccount",
    "TokenBalance",
    "TokenExtensionType",
    "TokenMetadata",
    "TokenMint",
    "ToolError",
    "Transaction",
    "TransactionConfig",
    "TransactionExpiredError",
    "TransactionFailedError",
    "TransactionOutcomeUnknownError",
    "TransactionStatusError",
    "TransferFeeConfig",
    "UnsupportedTokenExtensionError",
    "VersionedTransaction",
    "anchor_account_discriminator",
    "anchor_event_discriminator",
    "anchor_instruction_discriminator",
    "calculate_transfer_fee",
    "create_account",
    "create_associated_token_account",
    "create_memo",
    "create_qr",
    "create_sign_in_message",
    "create_transfer",
    "decode_instruction",
    "decode_transaction",
    "encode_url",
    "fetch_transaction",
    "find_reference",
    "generate_mnemonic",
    "get_associated_token_address",
    "is_valid_mnemonic",
    "keypair_from_mnemonic",
    "lamport_to_sol",
    "mint_to_checked",
    "parse_mint",
    "parse_token_account",
    "parse_url",
    "set_compute_unit_limit",
    "set_compute_unit_price",
    "sign_offchain_message",
    "sol_to_lamport",
    "token_amount_to_base_units",
    "transfer",
    "transfer_checked",
    "validate_transfer",
    "verify_offchain_message",
    "verify_sign_in",
    "verify_wallet_signature",
]
