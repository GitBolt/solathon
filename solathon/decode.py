"""Turn Solana transactions and instructions into readable, typed data.

Use this module to explain what a transaction does, to check a transaction
before signing it, or to see how much a wallet received. It needs no network
access and no Rust bindings.

* :func:`decode_transaction` decodes a whole transaction: solathon objects, raw
  bytes, base64 text, or the JSON returned by ``getTransaction``.
* :func:`decode_instruction` decodes one instruction.
* :func:`balance_changes` reports SOL and token deltas from transaction metadata.

Decoded programs: System, Compute Budget, Memo, SPL Token, Token-2022 (including
its extension, metadata and group instructions, but not confidential transfers),
Associated Token Account, Stake, and Address Lookup Table. Anything else comes
back as an ``"unknown"`` record that still carries the raw accounts and data.

Example:
    >>> from solathon import PublicKey
    >>> from solathon.core.instructions import transfer
    >>> from solathon.decode import decode_instruction
    >>> payer = PublicKey("9B5XszUGdMaxCZ7uSQhPzdks5ZQSmWxrmzCSvtJ6Ns6g")
    >>> payee = PublicKey("4fYNw3dojWmQ4dXtSGE9epjRGy9pFSx62YypT7avPYvA")
    >>> decoded = decode_instruction(transfer(payer, payee, 1_500_000_000))
    >>> decoded.program, decoded.name, decoded.args
    ('system', 'transfer', {'lamports': 1500000000})
    >>> decoded.summary
    'Transfer 1.5 SOL from 9B5X...Ns6g to 4fYN...PYvA'
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Context, Decimal
from enum import IntEnum
from string import Formatter
from typing import Any

from .borsh import BorshReader, spl_discriminator
from .core.base58 import b58decode, b58encode_str
from .core.compute_budget import COMPUTE_BUDGET_PROGRAM_ID
from .core.instructions import (
    MEMO_PROGRAM_ID,
    MEMO_V1_PROGRAM_ID,
    AccountMeta,
    Instruction,
)
from .core.layouts import (
    SYSTEM_PROGRAM_ID,
    SYSVAR_CLOCK_ID,
    SYSVAR_RENT_ID,
    SYSVAR_STAKE_HISTORY_ID,
)
from .core.message import CompiledInstruction, Message, MessageHeader, decode_length_at
from .programs.address_lookup_table import ADDRESS_LOOKUP_TABLE_PROGRAM_ID
from .programs.stake import STAKE_CONFIG_ID, STAKE_PROGRAM_ID, StakeAuthorize
from .publickey import PublicKey
from .token import (
    ASSOCIATED_TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    AuthorityType,
    TokenAccountState,
    TokenExtensionType,
)
from .transaction import DEFAULT_SIGNATURE, SIGNATURE_LENGTH, PKSigPair, Transaction
from .versioned import (
    AddressLookupTableAccount,
    MessageAddressTableLookup,
    MessageV0,
    MessageV1,
    TransactionConfig,
    VersionedTransaction,
)

MEMO_V4_PROGRAM_ID = PublicKey("Memo4c2pN8afCj432Lb7RMVKi9PbQnnW7ewFFaV3oAH")

_MAX_COMPUTE_UNIT_LIMIT = 1_400_000
_UNKNOWN = "unknown"
_ZERO_KEY = bytes(32)
_MAX_QUOTED = 200


@dataclass(frozen=True, slots=True)
class UnresolvedAccount:
    """An account of a v0 transaction whose address is not known yet.

    A v0 transaction names some accounts only by their position in an on-chain
    address lookup table. Without the table contents the address is unknown, and
    the decoder reports this placeholder rather than guessing. Pass
    ``loaded_addresses`` to :func:`decode_transaction` to resolve it.

    Attributes:
        lookup_table: Address of the lookup table account.
        index: Position of the address inside that table.
        is_writable: Whether the transaction asks for write access.

    Example:
        >>> table = PublicKey("4fYNw3dojWmQ4dXtSGE9epjRGy9pFSx62YypT7avPYvA")
        >>> str(UnresolvedAccount(table, 7, True))
        'unresolved:4fYNw3dojWmQ4dXtSGE9epjRGy9pFSx62YypT7avPYvA[7]'
    """

    lookup_table: PublicKey
    index: int
    is_writable: bool

    def __str__(self) -> str:
        return f"unresolved:{self.lookup_table}[{self.index}]"


AccountRef = PublicKey | UnresolvedAccount
"""A resolved address, or a placeholder for one held in a lookup table."""


@dataclass(frozen=True, slots=True)
class DecodedInstruction:
    """One instruction, decoded into names, arguments and account roles.

    ``name`` matches the solathon function that builds the instruction whenever
    there is one (``transfer_checked``, ``create_account``, ``delegate_stake``).
    Associated Token Account instructions are named ``create``,
    ``create_idempotent`` and ``recover_nested``. For SPL Token and Token-2022
    the keys of ``args`` and ``accounts`` also match the builder's parameters.

    Attributes:
        program: ``"system"``, ``"compute-budget"``, ``"memo"``, ``"spl-token"``,
            ``"token-2022"``, ``"associated-token"``, ``"stake"``,
            ``"address-lookup-table"`` or ``"unknown"``.
        program_id: Address of the invoked program.
        name: Snake-case instruction name, or ``"unknown"``.
        args: Decoded arguments. Amounts are integers in base units or lamports.
        accounts: Account address by role. A few keys hold a list instead:
            ``multisig_signers``, ``signers``, ``sources`` and
            ``additional_accounts`` (accounts beyond those the instruction
            defines, such as transfer-hook accounts or Solana Pay references).
        raw_accounts: Every account in order. The signer and writable flags are
            those of the whole transaction when decoded from one.
        data: The raw instruction data.

    Example:
        >>> from solathon.core.compute_budget import set_compute_unit_limit
        >>> decode_instruction(set_compute_unit_limit(200_000)).args
        {'units': 200000}
    """

    program: str
    program_id: PublicKey
    name: str
    args: dict[str, Any]
    accounts: dict[str, AccountRef | list[AccountRef]]
    raw_accounts: tuple[AccountMeta, ...]
    data: bytes
    _text: str = field(default="", repr=False, compare=False)

    @property
    def is_known(self) -> bool:
        """Whether the instruction was recognised and fully decoded.

        Returns:
            ``False`` when ``name`` is ``"unknown"``, or for a token ``"batch"``
            when any inner instruction is not known. Do not sign a transaction
            on the strength of its summary when this is ``False``.

        Example:
            >>> decode_instruction((PublicKey(bytes([7] * 32)), [], b"")).is_known
            False
        """
        if self.name == _UNKNOWN:
            return False
        if self.name == "batch":
            return all(item.is_known for item in self.args["instructions"])
        return True

    def __str__(self) -> str:
        return self.summary

    @property
    def summary(self) -> str:
        """One plain-English sentence describing the instruction.

        Addresses are shortened for reading. Compare the full addresses in
        ``accounts`` before trusting a transaction, because look-alike addresses
        can share their first and last characters. Text taken from the chain,
        such as memos, is quoted and must be treated as untrusted.

        Returns:
            A single line of text.

        Example:
            >>> from solathon.core.instructions import create_memo
            >>> decode_instruction(create_memo("gm")).summary
            'Memo: "gm"'
        """
        if self.name == "batch":
            inner = self.args["instructions"]
            return f"Batch of {len(inner)}: " + "; ".join(i.summary for i in inner)
        if not self.is_known:
            label = (
                f"program {self.program_id}"
                if self.program == _UNKNOWN
                else f"{self.program} program"
            )
            return (
                f"Unrecognized instruction for {label} with "
                f"{len(self.raw_accounts)} accounts and {len(self.data)} bytes of data"
            )
        return _FORMATTER.vformat(self._text, (), {**self.accounts, **self.args})

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable data.

        Returns:
            A dict with addresses as base58 strings, ``data`` as hex, and enum
            values as lower-case names. Integers stay integers, and u64 values
            can exceed what JavaScript numbers hold exactly.

        Example:
            >>> from solathon.core.instructions import create_memo
            >>> decode_instruction(create_memo("gm")).to_dict()["args"]
            {'text': 'gm'}
        """
        return {
            "program": self.program,
            "program_id": str(self.program_id),
            "name": self.name,
            "args": _to_json(self.args),
            "accounts": _to_json(self.accounts),
            "raw_accounts": [
                {
                    "public_key": str(meta.public_key),
                    "is_signer": meta.is_signer,
                    "is_writable": meta.is_writable,
                }
                for meta in self.raw_accounts
            ],
            "data": self.data.hex(),
            "summary": self.summary,
        }


@dataclass(frozen=True, slots=True)
class TokenBalanceChange:
    """How much of one token one wallet gained or lost.

    Attributes:
        owner: Wallet that owns the token accounts, or ``None`` when the RPC
            response does not name it (old transactions).
        mint: Token mint.
        amount: Change in base units. Negative when tokens left the wallet.
        decimals: Decimals of the mint.

    Example:
        >>> mint = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        >>> TokenBalanceChange(None, mint, -2_500_000, 6).ui_amount
        Decimal('-2.500000')
    """

    owner: PublicKey | None
    mint: PublicKey
    amount: int
    decimals: int

    @property
    def ui_amount(self) -> Decimal:
        """The change in whole tokens.

        Returns:
            An exact :class:`~decimal.Decimal`, ``amount / 10**decimals``. It does
            not apply Token-2022 interest or scaled-amount multipliers.

        Example:
            >>> key = PublicKey(bytes([7] * 32))
            >>> TokenBalanceChange(key, key, 1, 2).ui_amount
            Decimal('0.01')
        """
        return _scale(self.amount, self.decimals)


@dataclass(frozen=True, slots=True)
class BalanceChanges:
    """Balance deltas of one executed transaction. Unchanged balances are left out.

    Attributes:
        sol: Lamport change by account. The fee payer's value includes the
            network fee. A token account's value is its lamport change (rent or
            any wrapped SOL), not token units.
        tokens: Token change by ``(owner, mint)``, added up over all token
            accounts the owner holds for that mint.

    Example:
        >>> key = PublicKey(bytes([7] * 32))
        >>> changes = balance_changes({"preBalances": [9], "postBalances": [4]}, [key])
        >>> changes.sol[key]
        -5
    """

    sol: dict[PublicKey, int]
    tokens: dict[tuple[PublicKey | None, PublicKey], TokenBalanceChange]

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable data.

        Returns:
            ``{"sol": {address: lamports}, "tokens": [{owner, mint, amount,
            decimals, ui_amount}]}`` with ``ui_amount`` as a string.

        Example:
            >>> BalanceChanges({}, {}).to_dict()
            {'sol': {}, 'tokens': []}
        """
        return {
            "sol": {str(key): value for key, value in self.sol.items()},
            "tokens": [
                {
                    "owner": None if change.owner is None else str(change.owner),
                    "mint": str(change.mint),
                    "amount": change.amount,
                    "decimals": change.decimals,
                    "ui_amount": format(change.ui_amount, "f"),
                }
                for change in self.tokens.values()
            ],
        }


@dataclass(frozen=True, slots=True)
class DecodedTransaction:
    """A decoded transaction. Build it with :func:`decode_transaction`.

    Attributes:
        version: ``"legacy"``, ``0`` or ``1``.
        fee_payer: Account that pays the fee.
        recent_blockhash: Blockhash or nonce, or ``None`` if not set yet.
        signatures: Base58 signatures in signer order. ``None`` marks a
            signature that is still missing. They are not verified here.
        signers: Accounts that must sign, fee payer first.
        account_keys: All accounts: static ones, then those loaded from lookup
            tables (writable first).
        writable_accounts: Accounts the transaction requests write access to.
        instructions: Decoded top-level instructions in order.
        inner_instructions: Program-to-program calls by the index of the
            top-level instruction that made them. Empty without metadata. Their
            signer flags are those of the transaction, so accounts signed for by
            a program (PDAs) are not marked as signers.
        address_table_lookups: Lookup tables used by a v0 transaction.
        compute_unit_limit: Requested compute unit limit, if any.
        compute_unit_price: Requested price in micro-lamports per unit, if any.
            Always ``None`` for v1, which states a total fee instead.
        priority_fee_lamports: Priority fee in lamports. ``None`` when a price is
            set without a limit, because the fee then depends on the default
            limit chosen by the cluster.
        loaded_accounts_data_size_limit: Requested account data limit, if any.
        heap_size: Requested heap size in bytes, if any.
        fee_lamports: Total fee charged, from metadata.
        error: Execution error from metadata, or ``None``.
        balance_changes: SOL and token deltas, when metadata has balances.

    Example:
        >>> from solathon import Keypair, Transaction
        >>> from solathon.core.instructions import transfer
        >>> payer = Keypair().public_key
        >>> tx = Transaction(fee_payer=payer, instructions=[transfer(payer, payer, 5)])
        >>> decoded = decode_transaction(tx)
        >>> decoded.version, decoded.instructions[0].name, decoded.signatures
        ('legacy', 'transfer', (None,))
    """

    version: str | int
    fee_payer: PublicKey
    recent_blockhash: str | None
    signatures: tuple[str | None, ...]
    signers: tuple[PublicKey, ...]
    account_keys: tuple[AccountRef, ...]
    writable_accounts: tuple[AccountRef, ...]
    instructions: tuple[DecodedInstruction, ...]
    inner_instructions: dict[int, tuple[DecodedInstruction, ...]]
    address_table_lookups: tuple[MessageAddressTableLookup, ...]
    compute_unit_limit: int | None
    compute_unit_price: int | None
    priority_fee_lamports: int | None
    loaded_accounts_data_size_limit: int | None
    heap_size: int | None
    fee_lamports: int | None
    error: Any
    balance_changes: BalanceChanges | None
    succeeded: bool | None = None

    @property
    def unresolved_accounts(self) -> tuple[UnresolvedAccount, ...]:
        """Lookup-table accounts whose addresses are unknown.

        Returns:
            The placeholders, or an empty tuple when every address is known.

        Example:
            >>> from solathon import Keypair, Transaction
            >>> from solathon.core.instructions import transfer
            >>> payer = Keypair().public_key
            >>> instructions = [transfer(payer, payer, 5)]
            >>> tx = Transaction(fee_payer=payer, instructions=instructions)
            >>> decode_transaction(tx).unresolved_accounts
            ()
        """
        return tuple(k for k in self.account_keys if isinstance(k, UnresolvedAccount))

    @property
    def uses_durable_nonce(self) -> bool:
        """Whether the transaction starts by advancing a durable nonce.

        Returns:
            ``True`` if a signed copy stays valid until the nonce is advanced,
            instead of expiring after about a minute.

        Example:
            >>> from solathon import Keypair, Transaction
            >>> from solathon.core.instructions import advance_nonce_account
            >>> payer = Keypair().public_key
            >>> instructions = [advance_nonce_account(payer, payer)]
            >>> tx = Transaction(fee_payer=payer, instructions=instructions)
            >>> decode_transaction(tx).uses_durable_nonce
            True
        """
        return bool(self.instructions) and (
            self.instructions[0].name == "advance_nonce_account"
        )

    def __str__(self) -> str:
        return self.summary()

    def summary(self) -> str:
        """Explain the transaction in plain text.

        Returns:
            Several lines: version, fee payer, signers, status and fees when
            known, each instruction with its inner instructions, and balance
            changes when metadata was given. Quoted text such as memos comes
            from the transaction and must be treated as untrusted.

        Example:
            >>> from solathon import Keypair, Transaction
            >>> from solathon.core.instructions import create_memo
            >>> tx = Transaction(
            ...     fee_payer=Keypair().public_key, instructions=[create_memo("gm")]
            ... )
            >>> print(decode_transaction(tx).summary().splitlines()[-1])
            1. [memo] Memo: "gm"
        """
        kind = "Legacy" if self.version == "legacy" else f"Version {self.version}"
        lines = [
            f"{kind} transaction",
            f"Fee payer: {self.fee_payer}",
            f"Signers: {', '.join(map(str, self.signers))}",
        ]
        missing = sum(signature is None for signature in self.signatures)
        if missing:
            lines.append(f"Missing signatures: {missing} of {len(self.signatures)}")
        if self.uses_durable_nonce:
            lines.append("Uses a durable nonce: it does not expire like a blockhash")
        if self.succeeded is True:
            lines.append("Status: succeeded")
        elif self.succeeded is False:
            lines.append(
                f"Status: failed with {self.error}; its changes were rolled "
                "back, but the fee was charged"
            )
        elif self.fee_lamports is not None:
            lines.append("Status: unknown")
        if self.fee_lamports is not None:
            lines.append(f"Fee charged: {_sol(self.fee_lamports)}")
        budget = []
        if self.compute_unit_limit is not None:
            budget.append(f"limit {self.compute_unit_limit} units")
        if self.compute_unit_price is not None:
            budget.append(f"price {self.compute_unit_price} micro-lamports per unit")
        if self.priority_fee_lamports is None:
            budget.append("priority fee depends on the default compute limit")
        elif self.priority_fee_lamports:
            budget.append(f"priority fee {_sol(self.priority_fee_lamports)}")
        if budget:
            lines.append(f"Compute budget: {', '.join(budget)}")
        unresolved = len(self.unresolved_accounts)
        if unresolved:
            lines.append(
                f"Warning: {unresolved} accounts come from address lookup tables and "
                "are not resolved; pass loaded_addresses to see them"
            )
        lines.append("Instructions:")
        for number, instruction in enumerate(self.instructions, 1):
            lines.append(f"{number}. [{instruction.program}] {instruction.summary}")
            for step, inner in enumerate(
                self.inner_instructions.get(number - 1, ()), 1
            ):
                lines.append(f"   {number}.{step} [{inner.program}] {inner.summary}")
        changes = self.balance_changes
        if changes is not None and (changes.sol or changes.tokens):
            lines.append("Balance changes:")
            for key, lamports in changes.sol.items():
                lines.append(f"- {key}: {'+' if lamports > 0 else ''}{_sol(lamports)}")
            for change in changes.tokens.values():
                sign = "+" if change.amount > 0 else ""
                lines.append(
                    f"- {change.owner or 'unknown owner'}: "
                    f"{sign}{change.ui_amount:f} of mint {change.mint}"
                )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-serializable data.

        Returns:
            A dict with the same keys as the attributes. Addresses are base58
            strings, instruction data and lookup indexes are hex, and
            ``inner_instructions`` is keyed by the index as a string.

        Example:
            >>> import json
            >>> from solathon import Keypair, Transaction
            >>> from solathon.core.instructions import create_memo
            >>> tx = Transaction(
            ...     fee_payer=Keypair().public_key, instructions=[create_memo("gm")]
            ... )
            >>> json.loads(json.dumps(decode_transaction(tx).to_dict()))["version"]
            'legacy'
        """
        return {
            "version": self.version,
            "fee_payer": str(self.fee_payer),
            "recent_blockhash": self.recent_blockhash,
            "signatures": list(self.signatures),
            "signers": _to_json(self.signers),
            "account_keys": _to_json(self.account_keys),
            "writable_accounts": _to_json(self.writable_accounts),
            "instructions": _to_json(self.instructions),
            "inner_instructions": {
                str(index): _to_json(inner)
                for index, inner in self.inner_instructions.items()
            },
            "address_table_lookups": [
                {
                    "account_key": str(lookup.account_key),
                    "writable_indexes": lookup.writable_indexes.hex(),
                    "readonly_indexes": lookup.readonly_indexes.hex(),
                }
                for lookup in self.address_table_lookups
            ],
            "compute_unit_limit": self.compute_unit_limit,
            "compute_unit_price": self.compute_unit_price,
            "priority_fee_lamports": self.priority_fee_lamports,
            "loaded_accounts_data_size_limit": self.loaded_accounts_data_size_limit,
            "heap_size": self.heap_size,
            "fee_lamports": self.fee_lamports,
            "error": self.error,
            "balance_changes": (
                None if self.balance_changes is None else self.balance_changes.to_dict()
            ),
        }


# ============================================================================
# Text and JSON rendering
# ============================================================================


def _scale(amount: int, decimals: int) -> Decimal:
    # An exact shift: a u64 has 20 digits and decimals is a u8.
    return Decimal(amount).scaleb(-decimals, Context(prec=80))


def _sol(lamports: int) -> str:
    text = format(_scale(lamports, 9), "f").rstrip("0").rstrip(".")
    return f"{text} SOL"


def _short(key: AccountRef) -> str:
    if isinstance(key, UnresolvedAccount):
        return f"unresolved account {_short(key.lookup_table)}[{key.index}]"
    text = str(key)
    return f"{text[:4]}...{text[-4:]}"


def _to_json(value: Any) -> Any:
    if isinstance(value, IntEnum):
        return value.name.lower()
    if isinstance(value, (PublicKey, UnresolvedAccount)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, DecodedInstruction):
        return value.to_dict()
    if isinstance(value, dict):
        return {key: _to_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json(item) for item in value]
    return value


class _SummaryFormatter(Formatter):
    """Render template fields; ``{x:sol}`` prints lamports as SOL."""

    def format_field(self, value: Any, format_spec: str) -> str:
        if value is None:
            return "none"
        if format_spec == "sol":
            return _sol(value)
        if isinstance(value, (PublicKey, UnresolvedAccount)):
            return _short(value)
        if isinstance(value, IntEnum):
            return value.name.lower().replace("_", " ")
        if isinstance(value, str):
            # Escapes control characters, so chain text cannot fake extra lines.
            if len(value) > _MAX_QUOTED:
                value = value[:_MAX_QUOTED] + "..."
            return json.dumps(value)
        if isinstance(value, list):
            return str(len(value))
        return str(value)


_FORMATTER = _SummaryFormatter()


# ============================================================================
# Instruction tables
# ============================================================================


def _authority_type(reader: BorshReader) -> int:
    value = reader.read_u8()
    if value == 17:
        # PermissionedBurn, newer than some versions of AuthorityType.
        try:
            return AuthorityType(value)
        except ValueError:
            return value
    return AuthorityType(value)


def _nonzero_key(reader: BorshReader) -> PublicKey | None:
    raw = reader.read_fixed_bytes(32)
    return None if raw == _ZERO_KEY else PublicKey(raw)


def _rest(reader: BorshReader) -> bytes:
    return reader.read_fixed_bytes(reader.remaining)


def _extension_types(reader: BorshReader) -> list[int]:
    types: list[int] = []
    while reader.remaining:
        types.append(TokenExtensionType(reader.read_u16()))
    return types


def _metadata_field(reader: BorshReader) -> str:
    kind = reader.read_u8()
    if kind < 3:
        return ("name", "symbol", "uri")[kind]
    if kind == 3:
        return reader.read_string()
    raise ValueError("Unknown token metadata field")


def _lookup_addresses(reader: BorshReader) -> list[PublicKey]:
    return [reader.read_pubkey() for _ in range(reader.read_u64())]


_READERS: dict[str, Callable[[BorshReader], Any]] = {
    "u8": BorshReader.read_u8,
    "u16": BorshReader.read_u16,
    "i16": BorshReader.read_i16,
    "u32": BorshReader.read_u32,
    "u64": BorshReader.read_u64,
    "i64": BorshReader.read_i64,
    "f64": BorshReader.read_f64,
    "bool": BorshReader.read_bool,
    "key": BorshReader.read_pubkey,
    "key_or_zero": _nonzero_key,
    "key?": lambda r: r.read_option(BorshReader.read_pubkey),
    "u64?": lambda r: r.read_option(BorshReader.read_u64),
    "i64?": lambda r: r.read_option(BorshReader.read_i64),
    "string": BorshReader.read_string,
    "string64": lambda r: r.read_fixed_bytes(r.read_u64()).decode("utf-8"),
    "text": lambda r: _rest(r).decode("utf-8"),
    "authority_type": _authority_type,
    "account_state": lambda r: TokenAccountState(r.read_u8()),
    "extension_types": _extension_types,
    "metadata_field": _metadata_field,
    "stake_authorize": lambda r: StakeAuthorize(r.read_u32()),
    "keys": _lookup_addresses,
    "create_mode": lambda r: ("always", "idempotent")[r.read_u8()],
}

_SYSVARS = {
    "clock_sysvar": SYSVAR_CLOCK_ID,
    "rent_sysvar": SYSVAR_RENT_ID,
    "stake_history_sysvar": SYSVAR_STAKE_HISTORY_ID,
    "stake_config_account": STAKE_CONFIG_ID,
}


@dataclass(frozen=True, slots=True)
class _Spec:
    """How to decode one instruction.

    ``roles`` names accounts in order. ``?name`` is a sysvar that older builders
    pass and newer ones omit, recognised by its address. ``name?`` is optional.
    ``fields`` lists ``name:reader`` pairs. ``extra`` says what the remaining
    accounts are. ``exact`` rejects trailing data, as the program does.
    """

    name: str
    text: str
    roles: str = ""
    fields: str = ""
    extra: str = "additional_accounts"
    exact: bool = False


def _is_optional_sysvar(meta: AccountMeta, name: str) -> bool:
    # The account that follows an omitted sysvar is always a signer, and signers
    # cannot come from a lookup table, so an unresolved account is the sysvar.
    key = meta.public_key
    return isinstance(key, UnresolvedAccount) or key == _SYSVARS[name]


def _name_accounts(
    spec: _Spec, metas: Sequence[AccountMeta], args: dict[str, Any]
) -> dict[str, Any]:
    named: dict[str, Any] = {}
    position = 0
    for role in spec.roles.split():
        if role[0] == "?":
            role = role[1:]
            if position >= len(metas) or not _is_optional_sysvar(metas[position], role):
                continue
        elif role[-1] == "?":
            role = role[:-1]
            if position >= len(metas):
                break
        if position >= len(metas):
            raise ValueError("Instruction has too few accounts")
        named[role] = metas[position].public_key
        position += 1

    rest = list(metas[position:])
    if spec.extra == "withheld_sources":
        count = args.pop("source_count")
        if count > len(rest):
            raise ValueError("Instruction has too few accounts")
        split = len(rest) - count
        named["sources"] = [meta.public_key for meta in rest[split:]]
        rest = rest[:split]
    elif spec.extra in ("sources", "signers"):
        named[spec.extra] = [meta.public_key for meta in rest]
        rest = []
    if spec.extra in ("multisig_signers", "withheld_sources", "memo_signers"):
        key = "signers" if spec.extra == "memo_signers" else "multisig_signers"
        signers = [meta.public_key for meta in rest if meta.is_signer]
        if signers:
            named[key] = signers
        rest = [meta for meta in rest if not meta.is_signer]
    if rest:
        named["additional_accounts"] = [meta.public_key for meta in rest]
    return named


_Decoded = tuple[str, str, dict[str, Any], dict[str, Any]]


def _apply(spec: _Spec, metas: Sequence[AccountMeta], reader: BorshReader) -> _Decoded:
    args: dict[str, Any] = {}
    for item in spec.fields.split():
        name, kind = item.split(":")
        args[name] = _READERS[kind](reader)
    if spec.exact and reader.remaining:
        raise ValueError("Trailing instruction data")
    accounts = _name_accounts(spec, metas, args)
    return spec.name, spec.text, args, accounts


_SEED = "base:key seed:string64"
_SYSTEM: dict[int, _Spec] = {
    0: _Spec(
        "create_account",
        "Create account {new_account} with {lamports:sol} and {space} bytes, owned by "
        "program {owner}, paid by {source}",
        "source new_account",
        "lamports:u64 space:u64 owner:key",
    ),
    1: _Spec("assign", "Assign {account} to program {owner}", "account", "owner:key"),
    2: _Spec(
        "transfer",
        "Transfer {lamports:sol} from {source} to {destination}",
        "source destination",
        "lamports:u64",
    ),
    3: _Spec(
        "create_account_with_seed",
        "Create account {new_account} from base {base} and seed {seed} with "
        "{lamports:sol} and {space} bytes, owned by program {owner}, paid by {source}",
        "source new_account base_account?",
        f"{_SEED} lamports:u64 space:u64 owner:key",
    ),
    4: _Spec(
        "advance_nonce_account",
        "Advance durable nonce {nonce_account} with authority {nonce_authority}",
        "nonce_account recent_blockhashes_sysvar nonce_authority",
    ),
    5: _Spec(
        "withdraw_nonce_account",
        "Withdraw {lamports:sol} from nonce account {nonce_account} to {destination}",
        "nonce_account destination recent_blockhashes_sysvar rent_sysvar "
        "nonce_authority",
        "lamports:u64",
    ),
    6: _Spec(
        "initialize_nonce_account",
        "Initialize nonce account {nonce_account} with authority {nonce_authority}",
        "nonce_account recent_blockhashes_sysvar rent_sysvar",
        "nonce_authority:key",
    ),
    7: _Spec(
        "authorize_nonce_account",
        "Change the authority of nonce account {nonce_account} from {nonce_authority} "
        "to {new_authority}",
        "nonce_account nonce_authority",
        "new_authority:key",
    ),
    8: _Spec(
        "allocate", "Allocate {space} bytes for {account}", "account", "space:u64"
    ),
    9: _Spec(
        "allocate_with_seed",
        "Allocate {space} bytes for {account}, derived from base {base} and seed "
        "{seed}, owned by program {owner}",
        "account base_account",
        f"{_SEED} space:u64 owner:key",
    ),
    10: _Spec(
        "assign_with_seed",
        "Assign {account}, derived from base {base} and seed {seed}, to program "
        "{owner}",
        "account base_account",
        f"{_SEED} owner:key",
    ),
    11: _Spec(
        "transfer_with_seed",
        "Transfer {lamports:sol} from {source}, derived from base {base_account}, to "
        "{destination}",
        "source base_account destination",
        "lamports:u64 from_seed:string64 from_owner:key",
    ),
    12: _Spec(
        "upgrade_nonce_account",
        "Upgrade nonce account {nonce_account}",
        "nonce_account",
    ),
    13: _Spec(
        "create_account_allow_prefund",
        "Create account {new_account} with {space} bytes, owned by program {owner}, "
        "adding {lamports:sol}",
        "new_account source?",
        "lamports:u64 space:u64 owner:key",
    ),
}

_COMPUTE_BUDGET: dict[int, _Spec] = {
    1: _Spec(
        "request_heap_frame", "Request a heap of {bytes} bytes", fields="bytes:u32"
    ),
    2: _Spec(
        "set_compute_unit_limit",
        "Set the compute unit limit to {units}",
        fields="units:u32",
    ),
    3: _Spec(
        "set_compute_unit_price",
        "Set the compute unit price to {micro_lamports} micro-lamports",
        fields="micro_lamports:u64",
    ),
    4: _Spec(
        "set_loaded_accounts_data_size_limit",
        "Limit loaded account data to {bytes} bytes",
        fields="bytes:u32",
    ),
}

_MEMO = _Spec("memo", "Memo: {text}", fields="text:text", extra="memo_signers")

_ATA_CREATE = (
    "payer associated_token_account owner mint system_program token_program "
    "?rent_sysvar"
)
_ASSOCIATED_TOKEN: dict[int, _Spec] = {
    0: _Spec(
        "create",
        "Create associated token account {associated_token_account} of {owner} for "
        "mint {mint}, paid by {payer}",
        _ATA_CREATE,
        exact=True,
    ),
    1: _Spec(
        "create_idempotent",
        "Create associated token account {associated_token_account} of {owner} for "
        "mint {mint} if it does not exist, paid by {payer}",
        _ATA_CREATE,
        exact=True,
    ),
    2: _Spec(
        "recover_nested",
        "Recover tokens of mint {nested_token_mint} from nested account "
        "{nested_associated_account} to {destination_associated_account}",
        "nested_associated_account nested_token_mint destination_associated_account "
        "owner_associated_account owner_token_mint wallet_address token_program "
        "nested_token_program?",
        extra="multisig_signers",
        exact=True,
    ),
    3: _Spec(
        "create_with_args",
        "Create associated token account {associated_token_account} of {owner} for "
        "mint {mint} in mode {mode}, paid by {payer}",
        _ATA_CREATE,
        "mode:create_mode bump:u8 account_len:u32",
        exact=True,
    ),
}

_STAKE: dict[int, _Spec] = {
    0: _Spec(
        "initialize_stake",
        "Initialize stake account {stake_account} with staker {staker} and withdrawer "
        "{withdrawer}",
        "stake_account ?rent_sysvar",
        "staker:key withdrawer:key lockup_unix_timestamp:i64 lockup_epoch:u64 "
        "lockup_custodian:key",
    ),
    1: _Spec(
        "authorize_stake",
        "Change the {stake_authorize} authority of stake account {stake_account} from "
        "{authority} to {new_authority}",
        "stake_account ?clock_sysvar authority custodian?",
        "new_authority:key stake_authorize:stake_authorize",
    ),
    2: _Spec(
        "delegate_stake",
        "Delegate stake account {stake_account} to vote account {vote_account}",
        "stake_account vote_account ?clock_sysvar ?stake_history_sysvar "
        "?stake_config_account stake_authority",
    ),
    3: _Spec(
        "split_stake",
        "Split {lamports:sol} from stake account {stake_account} into "
        "{split_stake_account}",
        "stake_account split_stake_account stake_authority",
        "lamports:u64",
    ),
    4: _Spec(
        "withdraw_stake",
        "Withdraw {lamports:sol} from stake account {stake_account} to {destination}",
        "stake_account destination ?clock_sysvar ?stake_history_sysvar "
        "withdraw_authority custodian?",
        "lamports:u64",
    ),
    5: _Spec(
        "deactivate_stake",
        "Deactivate stake account {stake_account}",
        "stake_account ?clock_sysvar stake_authority",
    ),
    6: _Spec(
        "set_stake_lockup",
        "Set lockup of stake account {stake_account}: timestamp "
        "{lockup_unix_timestamp}, epoch {lockup_epoch}, custodian {lockup_custodian} "
        "(none means unchanged)",
        "stake_account authority",
        "lockup_unix_timestamp:i64? lockup_epoch:u64? lockup_custodian:key?",
    ),
    7: _Spec(
        "merge_stake",
        "Merge stake account {source} into {destination}",
        "destination source ?clock_sysvar ?stake_history_sysvar stake_authority",
    ),
    8: _Spec(
        "authorize_stake_with_seed",
        "Change the {stake_authorize} authority of stake account {stake_account} to "
        "{new_authority}, authorized by an address derived from {authority_base}",
        "stake_account authority_base ?clock_sysvar custodian?",
        "new_authority:key stake_authorize:stake_authorize authority_seed:string64 "
        "authority_owner:key",
    ),
    9: _Spec(
        "initialize_stake_checked",
        "Initialize stake account {stake_account} with staker {staker} and withdrawer "
        "{withdrawer}",
        "stake_account ?rent_sysvar staker withdrawer",
    ),
    10: _Spec(
        "authorize_stake_checked",
        "Change the {stake_authorize} authority of stake account {stake_account} from "
        "{authority} to {new_authority}",
        "stake_account ?clock_sysvar authority new_authority custodian?",
        "stake_authorize:stake_authorize",
    ),
    11: _Spec(
        "authorize_stake_checked_with_seed",
        "Change the {stake_authorize} authority of stake account {stake_account} to "
        "{new_authority}, authorized by an address derived from {authority_base}",
        "stake_account authority_base ?clock_sysvar new_authority custodian?",
        "stake_authorize:stake_authorize authority_seed:string64 authority_owner:key",
    ),
    12: _Spec(
        "set_stake_lockup_checked",
        "Set lockup of stake account {stake_account}: timestamp "
        "{lockup_unix_timestamp}, epoch {lockup_epoch} (none means unchanged)",
        "stake_account authority new_custodian?",
        "lockup_unix_timestamp:i64? lockup_epoch:u64?",
    ),
    13: _Spec("get_stake_minimum_delegation", "Read the minimum stake delegation"),
    14: _Spec(
        "deactivate_delinquent_stake",
        "Deactivate stake account {stake_account} delegated to delinquent vote account "
        "{vote_account}",
        "stake_account vote_account reference_vote_account",
    ),
    15: _Spec(
        "redelegate",
        "Redelegate stake account {stake_account} to vote account {vote_account}",
        "stake_account new_stake_account vote_account stake_config_account "
        "stake_authority",
    ),
    16: _Spec(
        "move_stake",
        "Move {lamports:sol} of active stake from {source} to {destination}",
        "source destination stake_authority",
        "lamports:u64",
    ),
    17: _Spec(
        "move_stake_lamports",
        "Move {lamports:sol} of unstaked lamports from {source} to {destination}",
        "source destination stake_authority",
        "lamports:u64",
    ),
}

_LOOKUP_TABLE: dict[int, _Spec] = {
    0: _Spec(
        "create_lookup_table",
        "Create address lookup table {lookup_table} with authority {authority}",
        "lookup_table authority payer system_program",
        "recent_slot:u64 bump_seed:u8",
    ),
    1: _Spec(
        "freeze_lookup_table",
        "Permanently freeze address lookup table {lookup_table}",
        "lookup_table authority",
    ),
    2: _Spec(
        "extend_lookup_table",
        "Add {new_addresses} addresses to lookup table {lookup_table}",
        "lookup_table authority payer? system_program?",
        "new_addresses:keys",
    ),
    3: _Spec(
        "deactivate_lookup_table",
        "Deactivate address lookup table {lookup_table}",
        "lookup_table authority",
    ),
    4: _Spec(
        "close_lookup_table",
        "Close address lookup table {lookup_table} and send its rent to {recipient}",
        "lookup_table authority recipient",
    ),
}


def _multisig(name: str, text: str, roles: str, fields: str = "") -> _Spec:
    return _Spec(name, text, roles, fields, "multisig_signers")


_CHECKED = "{amount} base units of mint {mint} ({decimals} decimals)"
_INITIALIZE_MINT = (
    "Initialize mint {mint} with {decimals} decimals, mint authority {mint_authority} "
    "and freeze authority {freeze_authority}"
)
_INITIALIZE_ACCOUNT = "Initialize token account {account} of {owner} for mint {mint}"
_MINT_FIELDS = "decimals:u8 mint_authority:key freeze_authority:key?"

_TOKEN: dict[int, _Spec] = {
    0: _Spec("initialize_mint", _INITIALIZE_MINT, "mint rent_sysvar", _MINT_FIELDS),
    1: _Spec(
        "initialize_account", _INITIALIZE_ACCOUNT, "account mint owner rent_sysvar"
    ),
    2: _Spec(
        "initialize_multisig",
        "Initialize {m}-of-{signers} multisig {multisig}",
        "multisig rent_sysvar",
        "m:u8",
        "signers",
    ),
    3: _multisig(
        "transfer",
        "Transfer {amount} base units from token account {source} to {destination}, "
        "authorized by {authority}",
        "source destination authority",
        "amount:u64",
    ),
    4: _multisig(
        "approve",
        "Allow {delegate} to spend {amount} base units from token account {source}",
        "source delegate owner",
        "amount:u64",
    ),
    5: _multisig(
        "revoke", "Revoke the delegate of token account {source}", "source owner"
    ),
    6: _multisig(
        "set_authority",
        "Change the {authority_type} authority of {account} from {current_authority} "
        "to {new_authority}",
        "account current_authority",
        "authority_type:authority_type new_authority:key?",
    ),
    7: _multisig(
        "mint_to",
        "Mint {amount} base units of mint {mint} to {destination}",
        "mint destination authority",
        "amount:u64",
    ),
    8: _multisig(
        "burn",
        "Burn {amount} base units of mint {mint} from {account}",
        "account mint owner",
        "amount:u64",
    ),
    9: _multisig(
        "close_account",
        "Close token account {account} and transfer all its lamports, including any "
        "wrapped SOL, to {destination}",
        "account destination owner",
    ),
    10: _multisig(
        "freeze_account",
        "Freeze token account {account} of mint {mint}",
        "account mint freeze_authority",
    ),
    11: _multisig(
        "thaw_account",
        "Thaw token account {account} of mint {mint}",
        "account mint freeze_authority",
    ),
    12: _multisig(
        "transfer_checked",
        f"Transfer {_CHECKED} from {{source}} to {{destination}}, authorized by "
        "{authority}",
        "source mint destination authority",
        "amount:u64 decimals:u8",
    ),
    13: _multisig(
        "approve_checked",
        f"Allow {{delegate}} to spend {_CHECKED} from {{source}}",
        "source mint delegate owner",
        "amount:u64 decimals:u8",
    ),
    14: _multisig(
        "mint_to_checked",
        f"Mint {_CHECKED} to {{destination}}",
        "mint destination authority",
        "amount:u64 decimals:u8",
    ),
    15: _multisig(
        "burn_checked",
        f"Burn {_CHECKED} from {{account}}",
        "account mint owner",
        "amount:u64 decimals:u8",
    ),
    16: _Spec(
        "initialize_account2",
        _INITIALIZE_ACCOUNT,
        "account mint rent_sysvar",
        "owner:key",
    ),
    17: _Spec(
        "sync_native",
        "Sync wrapped SOL account {account} with its lamports",
        "account",
    ),
    18: _Spec("initialize_account3", _INITIALIZE_ACCOUNT, "account mint", "owner:key"),
    19: _Spec(
        "initialize_multisig2",
        "Initialize {m}-of-{signers} multisig {multisig}",
        "multisig",
        "m:u8",
        "signers",
    ),
    20: _Spec("initialize_mint2", _INITIALIZE_MINT, "mint", _MINT_FIELDS),
    21: _Spec(
        "get_account_data_size",
        "Read the token account size required by mint {mint}",
        "mint",
        "extension_types:extension_types",
    ),
    22: _Spec(
        "initialize_immutable_owner",
        "No-op compatibility instruction for token account {account} "
        "(classic SPL Token does not make its owner permanent)",
        "account",
    ),
    23: _Spec(
        "amount_to_ui_amount",
        "Convert {amount} base units of mint {mint} to a display amount",
        "mint",
        "amount:u64",
    ),
    24: _Spec(
        "ui_amount_to_amount",
        "Convert display amount {ui_amount} of mint {mint} to base units",
        "mint",
        "ui_amount:text",
    ),
    38: _multisig(
        "withdraw_excess_lamports",
        "Withdraw excess lamports from {source} to {destination}",
        "source destination authority",
    ),
    45: _multisig(
        "unwrap_lamports",
        "Unwrap lamports (amount {amount}, none means all) from wrapped SOL account "
        "{source} to {destination}",
        "source destination authority",
        "amount:u64?",
    ),
}

_TOKEN_2022: dict[int, _Spec] = {
    **_TOKEN,
    22: _Spec(
        "initialize_immutable_owner",
        "Make the owner of token account {account} permanent",
        "account",
    ),
    25: _Spec(
        "initialize_mint_close_authority",
        "Set the close authority of mint {mint} to {close_authority}",
        "mint",
        "close_authority:key?",
    ),
    29: _multisig(
        "reallocate",
        "Grow token account {account} for {extension_types} extensions, paid by "
        "{payer}",
        "account payer system_program owner",
        "extension_types:extension_types",
    ),
    31: _Spec(
        "create_native_mint",
        "Create the Token-2022 wrapped SOL mint {native_mint}, paid by {payer}",
        "payer native_mint system_program",
    ),
    32: _Spec(
        "initialize_non_transferable_mint",
        "Make tokens of mint {mint} non-transferable",
        "mint",
    ),
    35: _Spec(
        "initialize_permanent_delegate",
        "Give {delegate} permanent power to transfer or burn any token of mint {mint}",
        "mint",
        "delegate:key",
    ),
}


def _pointer(tag: int, kind: str, field_name: str) -> dict[tuple[int, int], _Spec]:
    label = kind.replace("_", " ")
    return {
        (tag, 0): _Spec(
            f"initialize_{kind}_pointer",
            f"Point the {label} of mint {{mint}} to {{{field_name}}}, with authority "
            "{authority}",
            "mint",
            f"authority:key_or_zero {field_name}:key_or_zero",
            exact=True,
        ),
        (tag, 1): _Spec(
            f"update_{kind}_pointer",
            f"Point the {label} of mint {{mint}} to {{{field_name}}}",
            "mint authority",
            f"{field_name}:key_or_zero",
            "multisig_signers",
            exact=True,
        ),
    }


_TOKEN_EXTENSIONS: dict[tuple[int, int], _Spec] = {
    (26, 0): _Spec(
        "initialize_transfer_fee_config",
        "Charge a transfer fee of {transfer_fee_basis_points} basis points, at most "
        "{maximum_fee} base units, on mint {mint}",
        "mint",
        "transfer_fee_config_authority:key? withdraw_withheld_authority:key? "
        "transfer_fee_basis_points:u16 maximum_fee:u64",
    ),
    (26, 1): _multisig(
        "transfer_checked_with_fee",
        f"Transfer {_CHECKED} from {{source}} to {{destination}} with a fee of {{fee}} "
        "base units, authorized by {authority}",
        "source mint destination authority",
        "amount:u64 decimals:u8 fee:u64",
    ),
    (26, 2): _multisig(
        "withdraw_withheld_tokens_from_mint",
        "Withdraw withheld transfer fees from mint {mint} to {destination}",
        "mint destination withdraw_withheld_authority",
    ),
    (26, 3): _Spec(
        "withdraw_withheld_tokens_from_accounts",
        "Withdraw withheld transfer fees of mint {mint} from {sources} accounts to "
        "{destination}",
        "mint destination withdraw_withheld_authority",
        "source_count:u8",
        "withheld_sources",
    ),
    (26, 4): _Spec(
        "harvest_withheld_tokens_to_mint",
        "Collect withheld transfer fees from {sources} accounts into mint {mint}",
        "mint",
        extra="sources",
    ),
    (26, 5): _multisig(
        "set_transfer_fee",
        "Set the transfer fee of mint {mint} to {transfer_fee_basis_points} basis "
        "points, at most {maximum_fee} base units",
        "mint transfer_fee_config_authority",
        "transfer_fee_basis_points:u16 maximum_fee:u64",
    ),
    (28, 0): _Spec(
        "initialize_default_account_state",
        "Make new token accounts of mint {mint} start {state}",
        "mint",
        "state:account_state",
        exact=True,
    ),
    (28, 1): _Spec(
        "update_default_account_state",
        "Make new token accounts of mint {mint} start {state}",
        "mint freeze_authority",
        "state:account_state",
        "multisig_signers",
        exact=True,
    ),
    (30, 0): _multisig(
        "enable_required_memo_transfers",
        "Require a memo on transfers into token account {account}",
        "account owner",
    ),
    (30, 1): _multisig(
        "disable_required_memo_transfers",
        "Stop requiring a memo on transfers into token account {account}",
        "account owner",
    ),
    (33, 0): _Spec(
        "initialize_interest_bearing_mint",
        "Set the interest rate of mint {mint} to {rate} basis points, with authority "
        "{rate_authority}",
        "mint",
        "rate_authority:key_or_zero rate:i16",
        exact=True,
    ),
    (33, 1): _Spec(
        "update_interest_bearing_mint_rate",
        "Set the interest rate of mint {mint} to {rate} basis points",
        "mint rate_authority",
        "rate:i16",
        "multisig_signers",
        exact=True,
    ),
    (34, 0): _multisig(
        "enable_cpi_guard", "Enable the CPI guard on {account}", "account owner"
    ),
    (34, 1): _multisig(
        "disable_cpi_guard", "Disable the CPI guard on {account}", "account owner"
    ),
    (36, 0): _Spec(
        "initialize_transfer_hook",
        "Run program {transfer_hook_program_id} on every transfer of mint {mint}",
        "mint",
        "authority:key_or_zero transfer_hook_program_id:key_or_zero",
        exact=True,
    ),
    (36, 1): _Spec(
        "update_transfer_hook",
        "Change the transfer hook program of mint {mint} to {transfer_hook_program_id}",
        "mint authority",
        "transfer_hook_program_id:key_or_zero",
        "multisig_signers",
        exact=True,
    ),
    **_pointer(39, "metadata", "metadata_address"),
    **_pointer(40, "group", "group_address"),
    **_pointer(41, "group_member", "member_address"),
    (43, 0): _Spec(
        "initialize_scaled_ui_amount",
        "Scale displayed amounts of mint {mint} by {multiplier}, with authority "
        "{authority}",
        "mint",
        "authority:key_or_zero multiplier:f64",
        exact=True,
    ),
    (43, 1): _Spec(
        "update_scaled_ui_amount_multiplier",
        "Scale displayed amounts of mint {mint} by {multiplier} from Unix time "
        "{effective_timestamp}",
        "mint authority",
        "multiplier:f64 effective_timestamp:i64",
        "multisig_signers",
        exact=True,
    ),
    (44, 0): _Spec(
        "initialize_pausable_config",
        "Let {authority} pause mint {mint}",
        "mint",
        "authority:key_or_zero",
        exact=True,
    ),
    (44, 1): _multisig(
        "pause_mint",
        "Pause minting, burning and transfers of mint {mint}",
        "mint authority",
    ),
    (44, 2): _multisig(
        "resume_mint",
        "Resume minting, burning and transfers of mint {mint}",
        "mint authority",
    ),
    (46, 0): _Spec(
        "initialize_permissioned_burn",
        "Require {authority} to approve burns of mint {mint}",
        "mint",
        "authority:key",
        exact=True,
    ),
    (46, 1): _Spec(
        "permissioned_burn",
        "Burn {amount} base units of mint {mint} from {account}, approved by "
        "{permissioned_burn_authority}",
        "account mint permissioned_burn_authority owner",
        "amount:u64",
        "multisig_signers",
        exact=True,
    ),
    (46, 2): _Spec(
        "permissioned_burn_checked",
        f"Burn {_CHECKED} from {{account}}, approved by {{permissioned_burn_authority}}",
        "account mint permissioned_burn_authority owner",
        "amount:u64 decimals:u8",
        "multisig_signers",
        exact=True,
    ),
}


_TOKEN_INTERFACES: dict[bytes, _Spec] = {
    spl_discriminator(f"spl_token_{interface}_interface", name): spec
    for interface, name, spec in (
        (
            "metadata",
            "initialize_account",
            _Spec(
                "initialize_token_metadata",
                "Set metadata of mint {mint}: name {name}, symbol {symbol}, URI {uri}",
                "metadata update_authority mint mint_authority",
                "name:string symbol:string uri:string",
            ),
        ),
        (
            "metadata",
            "updating_field",
            _Spec(
                "update_token_metadata_field",
                "Set metadata field {field} of {metadata} to {value}",
                "metadata update_authority",
                "field:metadata_field value:string",
            ),
        ),
        (
            "metadata",
            "remove_key_ix",
            _Spec(
                "remove_token_metadata_key",
                "Remove metadata key {key} from {metadata}",
                "metadata update_authority",
                "idempotent:bool key:string",
            ),
        ),
        (
            "metadata",
            "update_the_authority",
            _Spec(
                "update_token_metadata_authority",
                "Change the metadata update authority of {metadata} to {new_authority}",
                "metadata current_authority",
                "new_authority:key_or_zero",
            ),
        ),
        (
            "metadata",
            "emitter",
            _Spec(
                "emit_token_metadata",
                "Return the metadata of {metadata}",
                "metadata",
                "start:u64? end:u64?",
            ),
        ),
        (
            "group",
            "initialize_token_group",
            _Spec(
                "initialize_token_group",
                "Create token group {group} for mint {mint} with at most {max_size} "
                "members",
                "group mint mint_authority",
                "update_authority:key_or_zero max_size:u64",
            ),
        ),
        (
            "group",
            "update_group_max_size",
            _Spec(
                "update_token_group_max_size",
                "Set the maximum size of token group {group} to {max_size}",
                "group update_authority",
                "max_size:u64",
            ),
        ),
        (
            "group",
            "update_authority",
            _Spec(
                "update_token_group_authority",
                "Change the update authority of token group {group} to {new_authority}",
                "group current_authority",
                "new_authority:key_or_zero",
            ),
        ),
        (
            "group",
            "initialize_member",
            _Spec(
                "initialize_token_group_member",
                "Add mint {member_mint} to token group {group}",
                "member member_mint member_mint_authority group group_update_authority",
            ),
        ),
    )
}


# ============================================================================
# Program decoders
# ============================================================================

_Decoder = Callable[[PublicKey, Sequence[AccountMeta], bytes], _Decoded]


def _by_u32(specs: dict[int, _Spec]) -> _Decoder:
    def decode(_: PublicKey, metas: Sequence[AccountMeta], data: bytes) -> _Decoded:
        reader = BorshReader(data)
        return _apply(specs[reader.read_u32()], metas, reader)

    return decode


def _by_u8(specs: dict[int, _Spec]) -> _Decoder:
    def decode(_: PublicKey, metas: Sequence[AccountMeta], data: bytes) -> _Decoded:
        reader = BorshReader(data)
        return _apply(specs[reader.read_u8()], metas, reader)

    return decode


def _decode_memo(_: PublicKey, metas: Sequence[AccountMeta], data: bytes) -> _Decoded:
    return _apply(_MEMO, metas, BorshReader(data))


def _decode_associated_token(
    _: PublicKey, metas: Sequence[AccountMeta], data: bytes
) -> _Decoded:
    # The original program took no data at all for Create.
    reader = BorshReader(data or b"\x00")
    return _apply(_ASSOCIATED_TOKEN[reader.read_u8()], metas, reader)


def _decode_token(
    program_id: PublicKey, metas: Sequence[AccountMeta], data: bytes
) -> _Decoded:
    is_2022 = program_id == TOKEN_2022_PROGRAM_ID
    reader = BorshReader(data)
    tag = reader.read_u8()
    if tag == 255:
        return _decode_token_batch(program_id, metas, reader)
    spec = (_TOKEN_2022 if is_2022 else _TOKEN).get(tag)
    if spec is None and is_2022:
        spec = _TOKEN_INTERFACES.get(data[:8])
        if spec is not None:
            reader = BorshReader(data, 8)
        else:
            spec = _TOKEN_EXTENSIONS[(tag, reader.read_u8())]
    if spec is None:
        raise ValueError("Unknown token instruction")
    return _apply(spec, metas, reader)


def _decode_token_batch(
    program_id: PublicKey, metas: Sequence[AccountMeta], reader: BorshReader
) -> _Decoded:
    inner: list[DecodedInstruction] = []
    position = 0
    while reader.remaining:
        count = reader.read_u8()
        data = reader.read_fixed_bytes(reader.read_u8())
        if position + count > len(metas):
            raise ValueError("Instruction has too few accounts")
        if data[:1] == b"\xff":
            raise ValueError("Token batches cannot be nested")
        inner.append(_decode(program_id, metas[position : position + count], data))
        position += count
    rest = [meta.public_key for meta in metas[position:]]
    accounts = {"additional_accounts": rest} if rest else {}
    return "batch", "", {"instructions": inner}, accounts


_PROGRAMS: dict[PublicKey, tuple[str, _Decoder]] = {
    SYSTEM_PROGRAM_ID: ("system", _by_u32(_SYSTEM)),
    COMPUTE_BUDGET_PROGRAM_ID: ("compute-budget", _by_u8(_COMPUTE_BUDGET)),
    MEMO_PROGRAM_ID: ("memo", _decode_memo),
    MEMO_V1_PROGRAM_ID: ("memo", _decode_memo),
    MEMO_V4_PROGRAM_ID: ("memo", _decode_memo),
    TOKEN_PROGRAM_ID: ("spl-token", _decode_token),
    TOKEN_2022_PROGRAM_ID: ("token-2022", _decode_token),
    ASSOCIATED_TOKEN_PROGRAM_ID: ("associated-token", _decode_associated_token),
    STAKE_PROGRAM_ID: ("stake", _by_u32(_STAKE)),
    ADDRESS_LOOKUP_TABLE_PROGRAM_ID: ("address-lookup-table", _by_u32(_LOOKUP_TABLE)),
}


def _decode(
    program_id: PublicKey, metas: Sequence[AccountMeta], data: bytes
) -> DecodedInstruction:
    program, decoder = _PROGRAMS.get(program_id, (_UNKNOWN, None))
    name, text, args, accounts = _UNKNOWN, "", {}, {}
    if decoder is not None:
        try:
            name, text, args, accounts = decoder(program_id, metas, data)
        except (ValueError, LookupError):
            pass
    return DecodedInstruction(
        program=program,
        program_id=program_id,
        name=name,
        args=args,
        accounts=accounts,
        raw_accounts=tuple(metas),
        data=data,
        _text=text,
    )


def decode_instruction(
    instruction: Instruction | tuple[Any, Sequence[Any], Any],
) -> DecodedInstruction:
    """Decode one instruction into its name, arguments and account roles.

    Args:
        instruction: A solathon :class:`~solathon.core.instructions.Instruction`,
            or a ``(program_id, accounts, data)`` tuple. In a tuple, ``accounts``
            holds :class:`AccountMeta` objects or plain addresses, and ``data`` is
            bytes. Plain addresses count as non-signers, so extra signers of a
            multisig are then listed under ``additional_accounts``.

    Returns:
        A :class:`DecodedInstruction`. Unknown programs, unknown instructions and
        malformed data give ``name == "unknown"`` with the raw accounts and data.

    Raises:
        TypeError: If ``instruction`` is neither form.
        ValueError: If a program id or account in a tuple is not a valid address.

    Example:
        >>> from solathon import PublicKey
        >>> from solathon.token import TOKEN_PROGRAM_ID, transfer_checked
        >>> usdc = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        >>> a, b, me = (PublicKey(bytes([n] * 32)) for n in (1, 2, 3))
        >>> decoded = decode_instruction(transfer_checked(a, usdc, b, me, 250_000, 6))
        >>> decoded.name, decoded.args
        ('transfer_checked', {'amount': 250000, 'decimals': 6})
        >>> decoded.accounts["mint"] == usdc
        True
    """
    if isinstance(instruction, Instruction):
        accounts, program_id, data = instruction
    elif isinstance(instruction, (tuple, list)) and len(instruction) == 3:
        program_id, accounts, data = instruction
    else:
        raise TypeError(
            "instruction must be an Instruction or a (program_id, accounts, data) tuple"
        )
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("instruction data must be bytes")
    metas = [
        meta
        if isinstance(meta, AccountMeta)
        else AccountMeta(PublicKey(meta), is_signer=False, is_writable=False)
        for meta in accounts
    ]
    return _decode(_key(program_id), metas, bytes(data))


# ============================================================================
# Transactions
# ============================================================================


def _key(value: Any) -> PublicKey:
    return value if isinstance(value, PublicKey) else PublicKey(value)


def _from_wire(raw: bytes) -> tuple[Message, list[bytes]]:
    if not raw:
        raise ValueError("Transaction is empty")
    if raw[0] != 0x81:
        count, offset = decode_length_at(raw, 0)
        start = offset + count * SIGNATURE_LENGTH
        if start >= len(raw):
            raise ValueError("Transaction ended before its message")
        if not raw[start] & 0x80:
            message, end = Message._from_buffer_at(raw, start)
            if end != len(raw):
                raise ValueError("Trailing bytes after legacy transaction")
            if count != message.header.num_required_signatures:
                raise ValueError("Signature count does not match the message header")
            return message, [
                raw[pos : pos + SIGNATURE_LENGTH]
                for pos in range(offset, start, SIGNATURE_LENGTH)
            ]
    transaction = VersionedTransaction.from_buffer(raw)
    return transaction.message, transaction.signatures


def _from_text(text: str, encoding: str) -> tuple[Message, list[bytes]]:
    if encoding == "base64":
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("Transaction is not valid base64") from error
    elif encoding == "base58":
        raw = b58decode(text)
    else:
        raise ValueError(f"Unsupported transaction encoding: {encoding!r}")
    return _from_wire(raw)


def _byte_list(value: Any, name: str, *, max_len: int = 256) -> bytes:
    if (
        not isinstance(value, (list, tuple))
        or len(value) > max_len
        or not all(type(x) is int and 0 <= x <= 255 for x in value)
    ):
        raise ValueError(f"{name} must be a list of integers from 0 to 255")
    return bytes(value)


def _from_json(
    transaction: Mapping[str, Any], version: Any
) -> tuple[Message, list[bytes | None]]:
    message = transaction["message"]
    if not isinstance(message, Mapping):
        raise ValueError("Transaction message must be a mapping")
    keys = message["accountKeys"]
    if not isinstance(keys, (list, tuple)):
        raise ValueError("accountKeys must be a list")
    if "header" not in message or any(isinstance(key, Mapping) for key in keys):
        raise ValueError(
            "jsonParsed transactions are already decoded; request the transaction "
            'with encoding "base64" or "json"'
        )
    if len(keys) > 256 or not all(isinstance(k, str) for k in keys):
        raise ValueError("accountKeys must be a list of at most 256 base58 strings")
    raw_header = message["header"]
    if not isinstance(raw_header, Mapping):
        raise ValueError("Transaction header must be a mapping")
    req_sigs = raw_header["numRequiredSignatures"]
    ro_signed = raw_header["numReadonlySignedAccounts"]
    ro_unsigned = raw_header["numReadonlyUnsignedAccounts"]
    if not (
        type(req_sigs) is int
        and 0 <= req_sigs <= 255
        and type(ro_signed) is int
        and 0 <= ro_signed <= 255
        and type(ro_unsigned) is int
        and 0 <= ro_unsigned <= 255
    ):
        raise ValueError("Transaction header counts must be integers from 0 to 255")
    header = MessageHeader(req_sigs, ro_signed, ro_unsigned)

    raw_instructions = message["instructions"]
    if not isinstance(raw_instructions, (list, tuple)):
        raise ValueError("Transaction instructions must be a list")
    instructions: list[CompiledInstruction] = []
    for item in raw_instructions:
        if not isinstance(item, Mapping):
            raise ValueError("Instruction entry must be a mapping")
        pid_idx = item["programIdIndex"]
        if not (type(pid_idx) is int and 0 <= pid_idx <= 255):
            raise ValueError("programIdIndex must be an integer from 0 to 255")
        raw_data = item["data"]
        if not isinstance(raw_data, str):
            raise ValueError("Instruction data must be a base58 string")
        instructions.append(
            CompiledInstruction(
                accounts=_byte_list(item["accounts"], "accounts"),
                program_id_index=pid_idx,
                data=b58decode(raw_data),
            )
        )

    blockhash = message["recentBlockhash"]
    if not isinstance(blockhash, str):
        raise ValueError("recentBlockhash must be a string")

    raw_sigs = transaction.get("signatures")
    signatures: list[bytes | None]
    if raw_sigs is None:
        signatures = [None] * header.num_required_signatures
    else:
        if not isinstance(raw_sigs, (list, tuple)):
            raise ValueError("signatures must be a list")
        if len(raw_sigs) != header.num_required_signatures:
            raise ValueError("Signature count does not match the message header")
        signatures = []
        for value in raw_sigs:
            if value is None:
                signatures.append(None)
            elif isinstance(value, str) and len(value) <= 88:
                sig = b58decode(value)
                if len(sig) != SIGNATURE_LENGTH:
                    raise ValueError("Invalid transaction signature")
                signatures.append(sig)
            else:
                raise ValueError("Invalid transaction signature")

    lookups = message.get("addressTableLookups")
    if lookups is not None and not isinstance(lookups, (list, tuple)):
        raise ValueError("addressTableLookups must be a list")
    config = message.get("transactionConfig")
    result: Message
    if version == 1 or (version is None and config is not None):
        config = config or {}
        if not isinstance(config, Mapping):
            raise ValueError("transactionConfig must be a mapping")
        result = MessageV1(
            header,
            list(keys),
            instructions,
            blockhash,
            TransactionConfig(
                priority_fee=config.get("priorityFee"),
                compute_unit_limit=config.get("computeUnitLimit"),
                loaded_accounts_data_size_limit=config.get(
                    "loadedAccountsDataSizeLimit"
                ),
                heap_size=config.get("heapSize"),
            ),
        )
    elif version == 0 or (version is None and lookups):
        parsed_lookups: list[MessageAddressTableLookup] = []
        for item in lookups or ():
            if not isinstance(item, Mapping):
                raise ValueError("addressTableLookups entries must be mappings")
            parsed_lookups.append(
                MessageAddressTableLookup(
                    PublicKey(item["accountKey"]),
                    _byte_list(item["writableIndexes"], "writableIndexes"),
                    _byte_list(item["readonlyIndexes"], "readonlyIndexes"),
                )
            )
        result = MessageV0(header, list(keys), instructions, blockhash, parsed_lookups)
    elif version in (None, "legacy"):
        result = Message(header, list(keys), instructions, blockhash)
    else:
        raise ValueError(f"Unsupported transaction version: {version!r}")
    result.sanitize()
    return result, signatures


def _from_legacy_object(
    transaction: Transaction,
) -> tuple[Message, list[bytes | None], str | None]:
    current = (
        transaction._message is not None
        and transaction._message_cache_state == transaction._current_message_state()
    )
    if current:
        message = transaction._message
        assert message is not None
        signatures = [pair.signature for pair in transaction.signatures]
        return message, signatures, message.recent_blockhash
    # Compile a copy, so that decoding never changes the caller's transaction,
    # and allow a blockhash that has not been fetched yet.
    blockhash = transaction.recent_blockhash
    if transaction.nonce_info is not None:
        blockhash = transaction.nonce_info.nonce
    copy = Transaction(
        fee_payer=transaction.fee_payer,
        nonce_info=transaction.nonce_info,
        recent_blockhash=blockhash or b58encode_str(_ZERO_KEY),
        signers=transaction.signers,
        instructions=transaction.instructions,
        signatures=[
            PKSigPair(pair.public_key, pair.signature)
            for pair in transaction.signatures
        ],
    )
    copy._derived_signers = transaction._derived_signers
    message = copy._message_and_signatures()
    return message, [pair.signature for pair in copy.signatures], blockhash


def _parse(
    tx: Any, meta: Mapping[str, Any] | None
) -> tuple[Message, Sequence[bytes | None], str | None, Mapping[str, Any] | None]:
    version: Any = None
    raw_response = getattr(tx, "raw", None)
    if isinstance(raw_response, Mapping):
        # A TransactionElement returned by Client.get_transaction.
        tx = raw_response
    if isinstance(tx, Mapping):
        if "result" in tx:
            tx = tx["result"]
            if not isinstance(tx, Mapping):
                raise ValueError("The RPC response contains no transaction")
        if "transaction" in tx:
            meta = tx.get("meta") if meta is None else meta
            version = tx.get("version")
            tx = tx["transaction"]

    signatures: Sequence[bytes | None]
    if isinstance(tx, Transaction):
        message, signatures, blockhash = _from_legacy_object(tx)
        return message, signatures, blockhash, meta
    if isinstance(tx, VersionedTransaction):
        tx.message.sanitize()
        message, signatures = tx.message, tx.signatures
    elif isinstance(tx, (bytes, bytearray, memoryview)):
        message, signatures = _from_wire(bytes(tx))
    elif isinstance(tx, str):
        message, signatures = _from_text(tx, "base64")
    elif isinstance(tx, (list, tuple)) and len(tx) == 2:
        message, signatures = _from_text(tx[0], tx[1])
    elif isinstance(tx, Mapping):
        try:
            message, signatures = _from_json(tx, version)
        except (KeyError, TypeError) as error:
            raise ValueError(f"Malformed transaction JSON: {error}") from error
    else:
        raise TypeError(f"Cannot decode a transaction from {type(tx).__name__}")
    return message, signatures, message.recent_blockhash, meta


def _validate_loaded_addresses(loaded: Any) -> tuple[list[PublicKey], list[PublicKey]]:
    if not isinstance(loaded, Mapping):
        raise ValueError("loadedAddresses must be a mapping")
    parsed: list[list[PublicKey]] = []
    for field_name in ("writable", "readonly"):
        entries = loaded.get(field_name)
        if entries is None:
            parsed.append([])
            continue
        if not isinstance(entries, (list, tuple)):
            raise ValueError(f"loadedAddresses[{field_name!r}] must be a list")
        parsed.append([_key(value) for value in entries])
    return parsed[0], parsed[1]


def _resolve_lookups(
    message: Message,
    loaded: Mapping[str, Sequence[Any]] | Iterable[AddressLookupTableAccount] | None,
) -> list[AccountRef]:
    lookups = message.address_table_lookups if isinstance(message, MessageV0) else ()
    writable: list[AccountRef] = [
        UnresolvedAccount(lookup.account_key, index, True)
        for lookup in lookups
        for index in lookup.writable_indexes
    ]
    readonly: list[AccountRef] = [
        UnresolvedAccount(lookup.account_key, index, False)
        for lookup in lookups
        for index in lookup.readonly_indexes
    ]
    if not loaded or not lookups:
        return [*writable, *readonly]
    if isinstance(loaded, Mapping):
        resolved_writable, resolved_readonly = _validate_loaded_addresses(loaded)
        if not resolved_writable and not resolved_readonly:
            return [*writable, *readonly]
        if len(resolved_writable) != len(writable) or len(resolved_readonly) != len(
            readonly
        ):
            raise ValueError(
                "loaded addresses do not match the transaction's table lookups"
            )
        return [*resolved_writable, *resolved_readonly]

    tables = {}
    for table in loaded:
        if not isinstance(table, AddressLookupTableAccount):
            raise TypeError(
                "loaded_addresses must be a writable/readonly mapping or contain "
                "AddressLookupTableAccount objects"
            )
        tables[table.key] = table.addresses

    def resolve(account: AccountRef) -> AccountRef:
        assert isinstance(account, UnresolvedAccount)
        addresses = tables.get(account.lookup_table)
        if addresses is None:
            return account
        if account.index >= len(addresses):
            raise ValueError(
                f"Lookup table {account.lookup_table} has no address {account.index}"
            )
        return addresses[account.index]

    return [resolve(account) for account in (*writable, *readonly)]


def _budget(
    message: Message, instructions: Sequence[DecodedInstruction]
) -> dict[str, int | None]:
    if isinstance(message, MessageV1):
        # Compute Budget instructions have no effect in a v1 transaction.
        config = message.config
        return {
            "compute_unit_limit": config.compute_unit_limit,
            "compute_unit_price": None,
            "priority_fee_lamports": config.priority_fee or 0,
            "loaded_accounts_data_size_limit": config.loaded_accounts_data_size_limit,
            "heap_size": config.heap_size,
        }
    found: dict[str, int] = {}
    for instruction in instructions:
        if instruction.program == "compute-budget" and instruction.is_known:
            (found[instruction.name],) = instruction.args.values()
    limit = found.get("set_compute_unit_limit")
    price = found.get("set_compute_unit_price")
    fee: int | None = 0
    if price:
        fee = None
        if limit is not None:
            fee = -(-price * min(limit, _MAX_COMPUTE_UNIT_LIMIT) // 1_000_000)
    return {
        "compute_unit_limit": limit,
        "compute_unit_price": price,
        "priority_fee_lamports": fee,
        "loaded_accounts_data_size_limit": found.get(
            "set_loaded_accounts_data_size_limit"
        ),
        "heap_size": found.get("request_heap_frame"),
    }


def decode_transaction(
    tx: Any,
    *,
    loaded_addresses: Mapping[str, Sequence[Any]]
    | Iterable[AddressLookupTableAccount]
    | None = None,
    meta: Mapping[str, Any] | None = None,
) -> DecodedTransaction:
    """Decode a transaction so that a person or an agent can read it.

    Signatures are not verified and nothing is fetched from the network.

    Args:
        tx: One of:

            * a solathon ``Transaction`` or ``VersionedTransaction`` (it is not
              modified, and may lack signatures or a blockhash);
            * serialized transaction bytes, or the same as a base64 string;
            * the result of ``getTransaction`` with encoding ``"json"`` or
              ``"base64"``, as a dict or as returned by ``Client.get_transaction``;
            * a ``[data, "base64"]`` or ``[data, "base58"]`` pair.
        loaded_addresses: Addresses behind the lookup tables of a v0 transaction:
            either ``{"writable": [...], "readonly": [...]}`` as in
            ``meta["loadedAddresses"]``, or a list of
            :class:`~solathon.versioned.AddressLookupTableAccount`. Pass the
            tables to check a v0 transaction that has not been sent yet. Without
            it, or metadata, such accounts are :class:`UnresolvedAccount` values.
        meta: Transaction metadata (the ``meta`` field of ``getTransaction``).
            Taken from ``tx`` when present there. It supplies inner instructions,
            loaded addresses, the fee, the error and balance changes.

    Returns:
        A :class:`DecodedTransaction`. Call ``summary()`` for text and
        ``to_dict()`` for JSON-serializable data.

    Raises:
        TypeError: If ``tx`` is not a supported kind of value.
        ValueError: If the transaction is malformed, uses ``jsonParsed`` encoding,
            or does not match the given loaded addresses or metadata.

    Example:
        Check a base64 transaction before signing it::

            decoded = decode_transaction(base64_text)
            print(decoded.summary())
            if decoded.unresolved_accounts or not all(
                instruction.is_known for instruction in decoded.instructions
            ):
                raise SystemExit("not everything in this transaction was understood")

        Explain a confirmed transaction::

            client = Client("https://api.mainnet-beta.solana.com")
            result = client.get_transaction(signature, encoding="base64")
            print(decode_transaction(result).summary())
    """
    message, signatures, blockhash, meta = _parse(tx, meta)
    if meta is not None and not isinstance(meta, Mapping):
        meta = getattr(meta, "raw", None)
        if not isinstance(meta, Mapping):
            raise TypeError("meta must be the metadata dict of getTransaction")
    if not message.header.num_required_signatures or not message.account_keys:
        raise ValueError("Transaction has no fee payer")

    meta_loaded = meta.get("loadedAddresses") if meta is not None else None
    has_meta_loaded = False
    if meta_loaded is not None:
        meta_writable, meta_readonly = _validate_loaded_addresses(meta_loaded)
        has_meta_loaded = bool(meta_writable or meta_readonly)

    if has_meta_loaded:
        meta_resolved = _resolve_lookups(message, meta_loaded)
        if loaded_addresses is not None:
            if isinstance(loaded_addresses, Mapping):
                exp_w, exp_r = _validate_loaded_addresses(loaded_addresses)
                if (
                    not exp_w
                    and not exp_r
                    and getattr(message, "address_table_lookups", ())
                ):
                    raise ValueError(
                        "loaded_addresses is empty while meta['loadedAddresses'] "
                        "provides lookup addresses"
                    )
            explicit_resolved = _resolve_lookups(message, loaded_addresses)
            resolved_lookups: list[AccountRef] = []
            for index, (exp, meta_key) in enumerate(
                zip(explicit_resolved, meta_resolved, strict=True)
            ):
                if isinstance(exp, PublicKey) and isinstance(meta_key, PublicKey):
                    if exp != meta_key:
                        raise ValueError(
                            "loaded_addresses disagrees with meta['loadedAddresses'] "
                            f"at lookup index {index}"
                        )
                    resolved_lookups.append(exp)
                elif isinstance(exp, PublicKey):
                    resolved_lookups.append(exp)
                else:
                    resolved_lookups.append(meta_key)
        else:
            resolved_lookups = meta_resolved
    else:
        resolved_lookups = _resolve_lookups(message, loaded_addresses)

    static = message.account_keys
    keys: list[AccountRef] = [*static, *resolved_lookups]
    metas = [
        AccountMeta(
            key,  # type: ignore[arg-type]
            message.is_account_signer(index),
            message.is_account_writable(index),
        )
        for index, key in enumerate(keys)
    ]
    signer_count = message.header.num_required_signatures

    instructions = tuple(
        _decode(
            static[item.program_id_index],
            [metas[index] for index in item.accounts],
            bytes(item.data),
        )
        for item in message.instructions
    )
    changes = None
    inner: dict[int, tuple[DecodedInstruction, ...]] = {}
    fee_lamports: int | None = None
    error: Any = None
    succeeded: bool | None = None
    if meta is not None:
        fee_lamports = meta.get("fee")
        if fee_lamports is not None and (
            type(fee_lamports) is not int or fee_lamports < 0
        ):
            raise ValueError("meta['fee'] must be a non-negative integer")
        if "err" in meta:
            error = meta["err"]
            succeeded = error is None
        raw_inner = meta.get("innerInstructions")
        if raw_inner is not None:
            inner = _decode_inner(raw_inner, metas, len(instructions))
        if meta.get("preBalances") is not None or meta.get("postBalances") is not None:
            changes = balance_changes(meta, keys)
    return DecodedTransaction(
        version=getattr(message, "VERSION", "legacy"),
        fee_payer=static[0],
        recent_blockhash=blockhash,
        signatures=tuple(
            None
            if signature is None or signature == DEFAULT_SIGNATURE
            else b58encode_str(signature)
            for signature in signatures
        ),
        signers=tuple(static[:signer_count]),
        account_keys=tuple(keys),
        writable_accounts=tuple(
            key for key, item in zip(keys, metas, strict=True) if item.is_writable
        ),
        instructions=instructions,
        inner_instructions=inner,
        address_table_lookups=tuple(getattr(message, "address_table_lookups", ())),
        **_budget(message, instructions),
        fee_lamports=fee_lamports,
        error=error,
        balance_changes=changes,
        succeeded=succeeded,
    )


def _decode_inner(
    groups: Any, metas: Sequence[AccountMeta], instruction_count: int
) -> dict[int, tuple[DecodedInstruction, ...]]:
    if not isinstance(groups, (list, tuple)):
        raise ValueError(
            "Inner instructions do not match the transaction; metadata must come from "
            'a request with encoding "base64" or "json"'
        )
    result: dict[int, tuple[DecodedInstruction, ...]] = {}
    for group in groups:
        if not isinstance(group, Mapping):
            raise ValueError("Inner instruction group must be a mapping")
        group_index = group.get("index")
        if not (type(group_index) is int and 0 <= group_index < instruction_count):
            raise ValueError("Inner instruction group index out of range")
        raw_items = group.get("instructions")
        if not isinstance(raw_items, (list, tuple)):
            raise ValueError("Inner instruction group instructions must be a list")
        decoded_items: list[DecodedInstruction] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise ValueError("Inner instruction must be a mapping")
            pid_idx = item.get("programIdIndex")
            if not (type(pid_idx) is int and 0 <= pid_idx < len(metas)):
                raise ValueError("Inner instruction programIdIndex out of range")
            raw_accounts = item.get("accounts")
            if not isinstance(raw_accounts, (list, tuple)) or not all(
                type(idx) is int and 0 <= idx < len(metas) for idx in raw_accounts
            ):
                raise ValueError("Inner instruction accounts out of range")
            raw_data = item.get("data")
            if not isinstance(raw_data, str):
                raise ValueError("Inner instruction data must be a base58 string")
            decoded_items.append(
                _decode(
                    metas[pid_idx].public_key,  # type: ignore[arg-type]
                    [metas[idx] for idx in raw_accounts],
                    b58decode(raw_data),
                )
            )
        result[group_index] = tuple(decoded_items)
    return result


def _parse_int_str(value: Any, name: str) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise ValueError(f"{name} must be a base-10 integer string")
    return int(value, 10)


def balance_changes(
    meta: Mapping[str, Any], account_keys: Sequence[Any]
) -> BalanceChanges:
    """Work out how much SOL and how many tokens each account gained or lost.

    Args:
        meta: Transaction metadata from ``getTransaction`` (any encoding), with
            ``preBalances``, ``postBalances``, ``preTokenBalances`` and
            ``postTokenBalances``.
        account_keys: Addresses of the transaction in message order, such as
            ``DecodedTransaction.account_keys``. Static keys alone are enough
            when ``meta`` has ``loadedAddresses``.

    Returns:
        A :class:`BalanceChanges`. Accounts and tokens that did not change are
        absent, so read values with ``.get(key, 0)``.

    Raises:
        ValueError: If ``meta`` has no balances or they do not match
            ``account_keys``.

    Example:
        >>> wallet = PublicKey(bytes([7] * 32))
        >>> usdc = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        >>> meta = {
        ...     "preBalances": [0],
        ...     "postBalances": [0],
        ...     "preTokenBalances": [],
        ...     "postTokenBalances": [
        ...         {
        ...             "accountIndex": 0,
        ...             "mint": str(usdc),
        ...             "owner": str(wallet),
        ...             "uiTokenAmount": {"amount": "2500000", "decimals": 6},
        ...         }
        ...     ],
        ... }
        >>> balance_changes(meta, [wallet]).tokens[(wallet, usdc)].ui_amount
        Decimal('2.500000')
    """
    before, after = meta.get("preBalances"), meta.get("postBalances")
    if before is None or after is None:
        raise ValueError("meta has no preBalances and postBalances")
    if not isinstance(before, (list, tuple)) or not isinstance(after, (list, tuple)):
        raise ValueError("preBalances and postBalances must be lists")
    if not all(type(x) is int and x >= 0 for x in before) or not all(
        type(x) is int and x >= 0 for x in after
    ):
        raise ValueError(
            "preBalances and postBalances must contain non-negative integers"
        )

    keys = list(account_keys)
    raw_loaded = meta.get("loadedAddresses")
    if raw_loaded is not None:
        loaded_w, loaded_r = _validate_loaded_addresses(raw_loaded)
        extra = [*loaded_w, *loaded_r]
    else:
        extra = []
    if extra and len(keys) + len(extra) == len(before):
        keys += extra
    elif extra and len(keys) == len(before) and len(keys) >= len(extra):
        for key, meta_addr in zip(keys[-len(extra) :], extra, strict=True):
            if isinstance(key, UnresolvedAccount) or _key(key) != meta_addr:
                raise ValueError("account_keys disagrees with meta['loadedAddresses']")
    if not len(keys) == len(before) == len(after):
        raise ValueError(
            f"account_keys has {len(keys)} entries but meta has balances for "
            f"{len(before)} accounts"
        )
    sol = {
        key if isinstance(key, UnresolvedAccount) else _key(key): post - pre
        for key, pre, post in zip(keys, before, after, strict=True)
        if post != pre
    }

    totals: dict[tuple[PublicKey | None, PublicKey], list[int]] = {}
    for sign, field_name in ((-1, "preTokenBalances"), (1, "postTokenBalances")):
        items = meta.get(field_name)
        if items is None:
            continue
        if not isinstance(items, (list, tuple)):
            raise ValueError(f"{field_name} must be a list")
        for item in items:
            if not isinstance(item, Mapping):
                raise ValueError(f"{field_name} entries must be mappings")
            if "accountIndex" in item:
                acc_idx = item["accountIndex"]
                if not (type(acc_idx) is int and 0 <= acc_idx < len(keys)):
                    raise ValueError(f"{field_name} accountIndex out of range")
            raw_mint = item.get("mint")
            if raw_mint is None:
                raise ValueError(f"{field_name} entry missing 'mint'")
            mint = _key(raw_mint)
            raw_owner = item.get("owner")
            owner = None if raw_owner is None else _key(raw_owner)
            ui_amount = item.get("uiTokenAmount")
            if not isinstance(ui_amount, Mapping):
                raise ValueError(f"{field_name} entry missing 'uiTokenAmount'")
            raw_amount = ui_amount.get("amount")
            decimals = ui_amount.get("decimals")
            if not (type(decimals) is int and 0 <= decimals <= 255):
                raise ValueError(
                    f"{field_name} decimals must be an integer from 0 to 255"
                )
            amount_val = _parse_int_str(raw_amount, f"{field_name} amount")
            slot = totals.setdefault((owner, mint), [0, decimals])
            slot[0] += sign * amount_val
    return BalanceChanges(
        sol=sol,  # type: ignore[arg-type]
        tokens={
            (owner, mint): TokenBalanceChange(owner, mint, amount, decimals)
            for (owner, mint), (amount, decimals) in totals.items()
            if amount
        },
    )


__all__ = [
    "AccountRef",
    "BalanceChanges",
    "DecodedInstruction",
    "DecodedTransaction",
    "TokenBalanceChange",
    "UnresolvedAccount",
    "balance_changes",
    "decode_instruction",
    "decode_transaction",
]
