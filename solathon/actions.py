"""One-call helpers for the things most programs do: send SOL, send tokens,
read balances, and land an arbitrary list of instructions.

They are methods on both clients, so the usual way to reach them is::

    from solathon import Client, Keypair

    wallet = Keypair.from_file("~/.config/solana/id.json")
    with Client("https://api.devnet.solana.com") as client:
        signature = client.transfer_sol(wallet, "B3Bh...A44ai", sol="0.01")
        signature = client.transfer_token(wallet, "B3Bh...A44ai", usdc_mint, amount="2.5")
        for balance in client.get_token_balances(wallet.public_key):
            print(balance.mint, balance.ui_amount)

Every helper has the same name on :class:`solathon.AsyncClient` and is awaited.

What ``send_instructions`` (which the transfer helpers use) does for you:

1. fetches a recent blockhash together with its expiry height;
2. simulates the transaction to size the compute-unit limit and to fail
   early, before anything is signed, with the program logs in the error;
3. optionally adds a priority fee taken from recent fees on the accounts the
   transaction writes to;
4. signs, sends, then rebroadcasts the same signed bytes every couple of
   seconds until the signature reaches the requested commitment or the
   blockhash expires. Rebroadcasting identical bytes can never pay twice.

The logic is written once as a generator of RPC requests and driven by a small
synchronous or asynchronous loop, so both clients behave identically.
"""

from __future__ import annotations

import asyncio
import base64
import math
import re
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from dataclasses import dataclass
from decimal import Context, Decimal
from typing import TYPE_CHECKING, Any, Literal

from .core.base58 import b58encode_str
from .core.compute_budget import (
    COMPUTE_BUDGET_PROGRAM_ID,
    set_compute_unit_limit,
    set_compute_unit_price,
)
from .core.instructions import (
    AccountMeta,
    Instruction,
    create_account,
    create_memo,
    transfer,
)
from .core.rpc import (
    TransactionStatusError,
    is_definite_rejection,
    unwrap_rpc_envelope,
)
from .core.types import Commitment
from .keypair import Keypair
from .publickey import PublicKey
from .transaction import Transaction
from .utils import RPCRequestError, sol_to_lamport

if TYPE_CHECKING:
    from .async_client import AsyncClient
    from .client import Client
    from .versioned import AddressLookupTableAccount

__all__ = [
    "CreatedToken",
    "create_token_plan",
    "mint_tokens_plan",
    "SimulationError",
    "TokenBalance",
    "TransactionExpiredError",
    "TransactionFailedError",
    "TransactionOutcomeUnknownError",
    "run_plan",
    "run_plan_async",
]

MAX_COMPUTE_UNITS = 1_400_000
_SET_LIMIT = 2  # ComputeBudget SetComputeUnitLimit discriminator
_SET_PRICE = 3  # ComputeBudget SetComputeUnitPrice discriminator
_STALE_BLOCKHASH_SECONDS = 10.0
_RANK = {"processed": 0, "confirmed": 1, "finalized": 2}
_U64_MAX = 2**64 - 1

Auto = Literal["auto"]
_Plan = Generator[tuple[str, Any], Any, Any]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

# Likely causes for the failures people hit most. They are worded as
# possibilities because the same error value can have several causes.
_HINTS: tuple[tuple[str, str], ...] = (
    (
        "AccountNotFound",
        "Most often the fee payer has no SOL on this cluster, so its account "
        "does not exist yet: fund it (on devnet or a local validator, "
        "client.airdrop(...)) and check the client points at the cluster you "
        "meant.",
    ),
    (
        "InsufficientFundsForRent",
        "An account would be left below the rent-exempt minimum. A brand-new "
        "wallet must receive at least "
        "client.get_minimum_balance_for_rent_exemption(0) lamports.",
    ),
    (
        "InsufficientFundsForFee",
        "The fee payer cannot cover the transaction fee.",
    ),
    (
        "BlockhashNotFound",
        "The node did not recognise the blockhash: it expired, belongs to "
        "another cluster, or the node is lagging.",
    ),
    (
        "ComputationalBudgetExceeded",
        "The transaction ran out of compute units. Raise compute_unit_limit or "
        "leave it as 'auto'.",
    ),
    (
        "ProgramFailedToComplete",
        "A program stopped early, most often because it ran out of compute "
        "units. Raise compute_unit_limit or leave it as 'auto'.",
    ),
)


_SHORTFALL = re.compile(r"Transfer: insufficient lamports (\d+), need (\d+)")


def _error_names(err: Any) -> list[str]:
    """The variant names in a structured cluster error, outermost first."""
    names: list[str] = []
    while True:
        if isinstance(err, str):
            names.append(err)
            return names
        if isinstance(err, dict) and len(err) == 1:
            ((name, err),) = err.items()
            names.append(name)
        elif isinstance(err, list) and err:
            err = err[-1]  # InstructionError: [index, inner error]
        else:
            return names


def _hint(err: Any) -> str:
    """Advice for a structured cluster error value (never for free-form logs)."""
    names = _error_names(err)
    for name, advice in _HINTS:
        if name in names:
            return f" {advice}"
    return ""


class SimulationError(RPCRequestError):
    """The transaction would fail, found by simulating it before sending.

    Raised before the transaction is submitted. ``err`` is the cluster's
    error value, ``logs`` the program log lines, and ``units_consumed`` how
    far execution got.
    """

    def __init__(self, err: Any, logs: Sequence[str] | None, units: int | None) -> None:
        self.err = err
        self.logs = list(logs or [])
        self.units_consumed = units
        tail = "\n".join(f"    {line}" for line in self.logs[-8:] if line)
        message = f"Transaction simulation failed: {err!r}.{_hint(err)}"
        for line in self.logs:
            # The System Program's own wording, so this cannot be confused
            # with another program's "insufficient funds".
            short = _SHORTFALL.fullmatch(str(line))
            if short:
                have, need = (_scale(int(value), 9) for value in short.groups())
                message += (
                    f" A SOL transfer needs {need.normalize(_EXACT):f} SOL but "
                    f"the sending account holds {have.normalize(_EXACT):f} SOL."
                )
                break
        if tail:
            message += f"\n  Last program logs:\n{tail}"
        super().__init__(message, data={"err": err, "logs": self.logs})


class TransactionFailedError(TransactionStatusError):
    """The transaction was included in a block but its execution failed.

    The fee was charged and its state changes were rolled back. ``signature``
    identifies it and ``err`` is the cluster's error value.
    """

    def __init__(self, signature: str, err: Any) -> None:
        self.err = err
        super().__init__(
            f"Transaction {signature} failed on chain: {err!r}.{_hint(err)}",
            signature,
            data=err,
        )


class TransactionExpiredError(TransactionStatusError):
    """The blockhash expired and the node has no record of the transaction.

    The finalized chain has moved past the transaction's last valid block
    height and a history lookup found nothing, so it almost certainly did not
    land. An RPC node that lags or drops history could still be wrong, so for
    payments look ``signature`` up once more before paying again.
    """

    def __init__(self, signature: str) -> None:
        super().__init__(
            f"Transaction {signature} expired: its blockhash is no longer valid "
            "and the node has no record of it, so it almost certainly did not "
            "land. Before paying again, confirm with "
            "client.get_signature_statuses([signature], "
            "search_transaction_history=True).",
            signature,
            data={"signature": signature},
        )


class TransactionOutcomeUnknownError(TransactionStatusError):
    """The transaction was submitted but its outcome could not be established.

    It may still land. Do not send a replacement until ``signature`` has been
    checked (``client.get_signature_statuses([signature],
    search_transaction_history=True)``) or its blockhash has expired
    (``last_valid_block_height`` has passed at finalized commitment).

    Attributes:
        signature: The submitted transaction's signature.
        last_valid_block_height: Last block height at which it can land.
        last_status: The most recent status the node reported, if any.
    """

    def __init__(
        self,
        signature: str,
        reason: str,
        *,
        last_valid_block_height: int | None = None,
        last_status: Any = None,
    ) -> None:
        self.last_valid_block_height = last_valid_block_height
        self.last_status = last_status
        super().__init__(
            f"Transaction {signature} was submitted but {reason}. Its outcome "
            "is unknown and it may still land: check the signature with "
            "client.get_signature_statuses([signature], "
            "search_transaction_history=True) before sending again.",
            signature,
            data={
                "signature": signature,
                "lastValidBlockHeight": last_valid_block_height,
                "status": last_status,
            },
        )


_EXACT = Context(prec=80)


def _scale(base_units: int, decimals: int) -> Decimal:
    """``base_units / 10**decimals`` exactly, whatever the caller's context."""
    return Decimal(base_units).scaleb(-decimals, _EXACT)


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class TokenBalance:
    """One token holding of a wallet.

    Attributes:
        mint: The token's mint address.
        token_account: The account that holds the tokens.
        owner: The wallet that owns ``token_account``.
        amount: Balance in base units (an exact integer).
        decimals: The mint's decimals.
        program_id: ``TOKEN_PROGRAM_ID`` or ``TOKEN_2022_PROGRAM_ID``.
        exists: ``False`` when the wallet has no account for this mint yet
            (the balance is then zero and ``token_account`` is the address
            its associated token account would have).
    """

    mint: PublicKey
    token_account: PublicKey
    owner: PublicKey
    amount: int
    decimals: int
    program_id: PublicKey
    exists: bool = True

    @property
    def ui_amount(self) -> Decimal:
        """The balance in whole tokens, as an exact :class:`~decimal.Decimal`.

        This is ``amount / 10**decimals``. Token-2022 mints with the scaled UI
        amount or interest-bearing extension display a different figure in
        wallets; ``amount`` (base units) is always the authoritative value.
        """
        return _scale(self.amount, self.decimals)

    @property
    def ui_amount_string(self) -> str:
        """The balance in whole tokens as plain decimal text, e.g. ``"12.5"``."""
        return f"{self.ui_amount:f}"

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form (addresses as base58, amounts as strings)."""
        return {
            "mint": str(self.mint),
            "token_account": str(self.token_account),
            "owner": str(self.owner),
            "amount": str(self.amount),
            "decimals": self.decimals,
            "ui_amount": self.ui_amount_string,
            "program_id": str(self.program_id),
            "exists": self.exists,
        }


# --------------------------------------------------------------------------- #
# Drivers: run a plan against a sync or an async client
# --------------------------------------------------------------------------- #


def _unwrap(client: Any, raw: Any) -> Any:
    return raw if client.clean_response else unwrap_rpc_envelope(raw)


def run_plan(client: Client, plan: _Plan) -> Any:
    """Drive a request plan with a synchronous :class:`solathon.Client`."""
    try:
        operation = next(plan)
        while True:
            try:
                if operation[0] == "sleep":
                    time.sleep(operation[1])
                    result = None
                else:
                    result = _unwrap(client, client.build_and_send_request(*operation))
            except Exception as error:
                operation = plan.throw(error)
            else:
                operation = plan.send(result)
    except StopIteration as done:
        return done.value


async def run_plan_async(client: AsyncClient, plan: _Plan) -> Any:
    """Drive a request plan with an :class:`solathon.AsyncClient`."""
    try:
        operation = next(plan)
        while True:
            try:
                if operation[0] == "sleep":
                    await asyncio.sleep(operation[1])
                    result = None
                else:
                    result = _unwrap(
                        client, await client.build_and_send_request(*operation)
                    )
            except Exception as error:
                operation = plan.throw(error)
            else:
                operation = plan.send(result)
    except StopIteration as done:
        return done.value


# --------------------------------------------------------------------------- #
# Argument handling
# --------------------------------------------------------------------------- #


def _key(value: PublicKey | str | Keypair, name: str) -> PublicKey:
    if isinstance(value, Keypair):
        return value.public_key
    if isinstance(value, PublicKey):
        return value
    if isinstance(value, str):
        try:
            return PublicKey(value)
        except ValueError as error:
            raise ValueError(
                f"{name} is not a valid Solana address: {value!r}"
            ) from error
    raise TypeError(f"{name} must be a PublicKey or a base58 address string")


def _signer(value: Any, name: str) -> Keypair:
    if not isinstance(value, Keypair):
        raise TypeError(
            f"{name} must be a Keypair that can sign (got {type(value).__name__}). "
            "Load one with Keypair.from_file(), Keypair.from_env() or "
            "Keypair.from_mnemonic()."
        )
    return value


def resolve_lamports(
    *, sol: Decimal | int | float | str | None, lamports: int | None
) -> int:
    """Turn exactly one of ``sol`` / ``lamports`` into a positive lamport count."""
    if (sol is None) == (lamports is None):
        raise ValueError(
            "Pass exactly one of sol= (whole SOL, e.g. sol='0.5') or lamports= "
            "(integer base units; 1 SOL = 1_000_000_000 lamports)"
        )
    if lamports is None:
        lamports = sol_to_lamport(sol)  # type: ignore[arg-type]
    if isinstance(lamports, bool) or not isinstance(lamports, int):
        raise TypeError("lamports must be an integer; use sol= for a decimal amount")
    if not 0 < lamports <= _U64_MAX:
        raise ValueError("the amount must be greater than zero")
    return lamports


def _check_commitment(commitment: str) -> None:
    if commitment not in ("processed", "confirmed", "finalized"):
        raise ValueError(
            "commitment must be 'processed', 'confirmed' or 'finalized'; "
            f"got {commitment!r}"
        )


def _state_commitment(commitment: str) -> str:
    """Commitment for reads that feed a send.

    Waiting for ``finalized`` must not also read finalized state: funds that
    arrived a second ago are confirmed but not yet finalized, and a finalized
    blockhash has already used up part of its short lifetime.
    """
    return "processed" if commitment == "processed" else "confirmed"


def _commitment_config(commitment: Commitment | None) -> list[dict[str, Any]]:
    if commitment is None:
        return []
    _check_commitment(commitment)
    return [{"commitment": commitment}]


# --------------------------------------------------------------------------- #
# Building and landing a transaction
# --------------------------------------------------------------------------- #


def _freeze(instruction: Instruction) -> Instruction:
    """Copy an instruction so later mutation by the caller cannot reach it."""
    if not isinstance(instruction, Instruction):
        raise TypeError(
            "instructions must be solathon Instruction objects, for example "
            "from solathon.core.instructions.transfer(...)"
        )
    return Instruction(
        keys=[
            AccountMeta(
                _key(meta.public_key, "instruction account"),
                bool(meta.is_signer),
                bool(meta.is_writable),
            )
            for meta in instruction.keys
        ],
        program_id=_key(instruction.program_id, "program_id"),
        data=bytes(instruction.data),
    )


def _wire(
    instructions: Sequence[Instruction],
    payer: Keypair,
    signers: Sequence[Keypair],
    blockhash: str,
    lookup_tables: Sequence[AddressLookupTableAccount],
    *,
    sign: bool,
) -> bytes:
    """Serialize a legacy transaction, or v0 when lookup tables are given."""
    if lookup_tables:
        from .versioned import MessageV0, VersionedTransaction

        message = MessageV0.compile(
            payer=payer.public_key,
            instructions=instructions,
            recent_blockhash=blockhash,
            lookup_tables=lookup_tables,
        )
        versioned = VersionedTransaction(message, signers if sign else ())
        if sign:
            versioned.sign()
        return versioned.serialize(require_all_signatures=sign)
    transaction = Transaction(
        fee_payer=payer.public_key,
        signers=list(signers) if sign else [signer.public_key for signer in signers],
        instructions=list(instructions),
        recent_blockhash=blockhash,
    )
    if sign:
        transaction.sign()
        return transaction.serialize()
    return transaction.serialize(require_all_signatures=False, verify_signatures=False)


def _sets_price(instruction: Instruction) -> bool:
    return instruction.program_id == COMPUTE_BUDGET_PROGRAM_ID and instruction.data[
        :1
    ] == bytes([_SET_PRICE])


def _writable_accounts(
    instructions: Sequence[Instruction], payer: PublicKey
) -> list[str]:
    seen: dict[str, None] = {str(payer): None}
    for instruction in instructions:
        for meta in instruction.keys:
            if meta.is_writable:
                seen.setdefault(str(meta.public_key), None)
    return list(seen)[:128]


def _first_status(result: Any) -> dict[str, Any] | None:
    """The status of the one signature asked about, or None when it is unknown.

    "Unknown to the node" feeds the expiry decision, so only an explicit
    ``[null]`` counts as that. Any other shape is a bad reply, reported as an
    error so the caller polls again instead of drawing a conclusion from it.
    """
    value = result.get("value") if isinstance(result, dict) else None
    if not isinstance(value, list) or len(value) != 1:
        raise ValueError("getSignatureStatuses returned a malformed reply")
    status = value[0]
    if status is not None and not isinstance(status, dict):
        raise ValueError("getSignatureStatuses returned a malformed status")
    return status


def _reached(status: dict[str, Any], commitment: str) -> bool:
    """Whether a well-formed status has reached ``commitment``.

    A status that does not say how far it got is treated as not there yet,
    never as success.
    """
    if "err" not in status:
        return False
    reported = status.get("confirmationStatus")
    if reported is None:
        # Nodes before 1.4 have no confirmationStatus and report rooted
        # transactions as confirmations: null.
        if "confirmations" not in status or status["confirmations"] is not None:
            return False
        reported = "finalized"
    elif reported not in _RANK:
        return False  # A level this code does not know is not a known success.
    return _RANK[reported] >= _RANK[commitment]


def _is_node_rejection(error: BaseException) -> bool:
    """True when the node's answer proves it did not accept the transaction.

    Only a first-attempt reply with one of the documented refusal codes
    (``core.rpc.DEFINITE_REJECTION_CODES``) counts. Everything else leaves the
    outcome open, because the bytes may have been forwarded even though no
    usable answer came back: timeouts, dropped connections, gateway errors,
    replies that are not JSON, internal errors, unknown codes, and any error
    that answers a *resent* request (the earlier attempt may have been
    accepted by another node).
    """
    return is_definite_rejection(error)


def _describe(error: BaseException) -> str:
    """Describe a failure without the RPC URL, which often holds an API key."""
    if isinstance(error, RPCRequestError):
        return str(error)
    status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return f"HTTP {status}"
    return type(error).__name__


def _track_plan(
    signature: str,
    *,
    commitment: str,
    last_valid_block_height: int | None,
    deadline: float | None,
    timeout: float | None,
    poll_interval: float,
    resend: tuple[str, Any] | None = None,
    rebroadcast_interval: float = 2.0,
) -> _Plan:
    """Wait for a submitted signature; the single confirmation loop."""
    status_request = (
        "getSignatureStatuses",
        [[signature], {"searchTransactionHistory": True}],
    )
    last_send = time.monotonic()
    last_status: dict[str, Any] | None = None
    failures = 0
    while True:
        try:
            status = _first_status((yield status_request))
            if status is not None:
                last_status = status
                if _reached(status, commitment):
                    # An error only counts once it is as settled as the caller
                    # asked for: a failure on a fork that is later dropped must
                    # not be reported while the transaction can still succeed.
                    if status["err"] is not None:
                        raise TransactionFailedError(signature, status["err"])
                    return signature
            else:
                if last_valid_block_height is not None:
                    # Finalized height: once it has passed, every block that
                    # could contain the transaction is final.
                    height = yield ("getBlockHeight", [{"commitment": "finalized"}])
                    if (
                        isinstance(height, int)
                        and not isinstance(height, bool)
                        and height > last_valid_block_height
                    ):
                        status = _first_status((yield status_request))
                        if status is None:
                            raise TransactionExpiredError(signature)
                        last_status = status
                        if _reached(status, commitment):
                            if status["err"] is not None:
                                raise TransactionFailedError(signature, status["err"])
                            return signature
                now = time.monotonic()
                if (
                    resend is not None
                    and now - last_send >= rebroadcast_interval
                    and (deadline is None or now < deadline)
                ):
                    last_send = now
                    try:
                        yield resend
                    except Exception:
                        pass  # Best effort; the status poll decides the outcome.
            # Only a complete round counts as healthy: a node that answers the
            # status but never the block height must not poll forever.
            failures = 0
        except (TransactionFailedError, TransactionExpiredError):
            raise
        except Exception as error:
            # A transient node or network error must not lose track of a
            # transaction that may still land.
            failures += 1
            if failures > 5:
                raise TransactionOutcomeUnknownError(
                    signature,
                    "its status could not be read after repeated RPC errors "
                    f"({_describe(error)})",
                    last_valid_block_height=last_valid_block_height,
                    last_status=last_status,
                ) from error
        if deadline is not None and time.monotonic() >= deadline:
            raise TransactionOutcomeUnknownError(
                signature,
                f"was not confirmed within {timeout:g} seconds",
                last_valid_block_height=last_valid_block_height,
                last_status=last_status,
            )
        pause = poll_interval
        if deadline is not None:
            pause = min(pause, max(deadline - time.monotonic(), 0.0))
        yield ("sleep", pause)


def send_instructions_plan(
    instructions: Iterable[Instruction],
    signers: Keypair | Sequence[Keypair],
    *,
    fee_payer: Keypair | None = None,
    compute_unit_limit: int | Auto | None = "auto",
    priority_fee: int | Auto | None = None,
    max_priority_fee: int = 1_000_000,
    lookup_tables: Sequence[AddressLookupTableAccount] = (),
    commitment: Commitment = "confirmed",
    skip_preflight: bool = False,
    timeout: float | None = 90.0,
    on_signature: Callable[[str], None] | None = None,
    poll_interval: float = 0.4,
    rebroadcast_interval: float = 2.0,
    _started: float | None = None,
) -> _Plan:
    """Request plan behind ``Client.send_instructions`` (see that method)."""
    # A helper that did its own reads first passes the time it began, so the
    # timeout covers the whole call.
    started = time.monotonic() if _started is None else _started
    # Private copies: nothing the caller mutates while this plan is suspended
    # can change what gets simulated versus what gets signed.
    instruction_list = [_freeze(instruction) for instruction in instructions]
    lookup_tables = tuple(lookup_tables)
    if not instruction_list:
        raise ValueError("instructions is empty: there is nothing to send")
    signer_list = [signers] if isinstance(signers, Keypair) else list(signers)
    if not signer_list and fee_payer is None:
        raise ValueError("signers is empty: pass at least the fee payer's Keypair")
    signer_list = [_signer(signer, "each signer") for signer in signer_list]
    payer = _signer(fee_payer, "fee_payer") if fee_payer is not None else signer_list[0]
    if all(signer.public_key != payer.public_key for signer in signer_list):
        signer_list.insert(0, payer)
    _check_commitment(commitment)
    if poll_interval <= 0 or rebroadcast_interval <= 0:
        raise ValueError("poll_interval and rebroadcast_interval must be positive")
    if timeout is not None and not (
        isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0
    ):
        raise ValueError("timeout must be a positive number of seconds, or None")
    for name, value in (
        ("compute_unit_limit", compute_unit_limit),
        ("priority_fee", priority_fee),
        ("max_priority_fee", max_priority_fee),
    ):
        if value is None or value == "auto":
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer, 'auto' or None")
    if on_signature is not None and not callable(on_signature):
        raise TypeError("on_signature must be callable")

    # Respect Compute Budget instructions the caller already included, per kind.
    present = {
        instruction.data[0]
        for instruction in instruction_list
        if instruction.program_id == COMPUTE_BUDGET_PROGRAM_ID and instruction.data
    }
    for tag, name, value in (
        (_SET_LIMIT, "compute_unit_limit", compute_unit_limit),
        (_SET_PRICE, "priority_fee", priority_fee),
    ):
        if tag in present and isinstance(value, int):
            raise ValueError(
                f"{name}={value} conflicts with a Compute Budget instruction "
                "already in instructions: set it in one place only"
            )
    if _SET_LIMIT in present:
        compute_unit_limit = None
    if _SET_PRICE in present:
        priority_fee = None

    deadline = None if timeout is None else started + timeout
    state = _state_commitment(commitment)
    latest = (yield ("getLatestBlockhash", [{"commitment": state}]))["value"]
    fetched = time.monotonic()
    blockhash: str = latest["blockhash"]
    last_valid_block_height: int = latest["lastValidBlockHeight"]

    unit_price: int | None = None
    if priority_fee == "auto":
        samples = yield (
            "getRecentPrioritizationFees",
            [_writable_accounts(instruction_list, payer.public_key)],
        )
        fees = sorted(
            int(entry["prioritizationFee"])
            for entry in samples or []
            if isinstance(entry, dict) and "prioritizationFee" in entry
        )
        if fees:
            unit_price = min(fees[int(round(0.75 * (len(fees) - 1)))], max_priority_fee)
    elif priority_fee is not None:
        unit_price = priority_fee
    price_instructions = [set_compute_unit_price(unit_price)] if unit_price else []

    simulated = False
    limit_instructions: list[Instruction] = []
    if compute_unit_limit == "auto":
        # Size with a zero price: the fee is price x limit, and the maximum
        # limit used here would otherwise demand far more than the real fee.
        draft = [
            set_compute_unit_limit(MAX_COMPUTE_UNITS),
            *([set_compute_unit_price(0)] if price_instructions else []),
            *(
                set_compute_unit_price(0) if _sets_price(instruction) else instruction
                for instruction in instruction_list
            ),
        ]
        unsigned = _wire(
            draft, payer, signer_list, blockhash, lookup_tables, sign=False
        )
        simulation = (
            yield (
                "simulateTransaction",
                [
                    base64.b64encode(unsigned).decode("ascii"),
                    {
                        "encoding": "base64",
                        "sigVerify": False,
                        "replaceRecentBlockhash": True,
                        "commitment": state,
                    },
                ],
            )
        )["value"]
        units = simulation.get("unitsConsumed")
        if simulation.get("err") is not None:
            raise SimulationError(simulation["err"], simulation.get("logs"), units)
        simulated = True
        if units:
            # Ten percent headroom, in integer arithmetic, plus a fixed cushion.
            limit = min(MAX_COMPUTE_UNITS, -(-units * 11 // 10) + 100)
            limit_instructions = [set_compute_unit_limit(limit)]
    elif compute_unit_limit is not None:
        limit_instructions = [set_compute_unit_limit(compute_unit_limit)]
    # compute_unit_limit=None leaves the cluster default of 200,000 units per
    # instruction, which is also what any priority fee is then charged on.

    def still_in_time() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise RPCRequestError(
                f"Preparing the transaction took longer than the {timeout:g} "
                "second timeout. Nothing was sent."
            )

    still_in_time()
    if time.monotonic() - fetched > _STALE_BLOCKHASH_SECONDS:
        # Still unsigned, so taking a fresher blockhash is free and safe.
        latest = (yield ("getLatestBlockhash", [{"commitment": state}]))["value"]
        blockhash = latest["blockhash"]
        last_valid_block_height = latest["lastValidBlockHeight"]
        still_in_time()

    final = [*limit_instructions, *price_instructions, *instruction_list]
    serialized = _wire(final, payer, signer_list, blockhash, lookup_tables, sign=True)
    signature = b58encode_str(serialized[1:65])
    encoded = base64.b64encode(serialized).decode("ascii")
    if on_signature is not None:
        # Lets the caller persist the signature before any bytes leave, so a
        # crash or cancellation can never orphan a payment.
        on_signature(signature)
    # The last point at which stopping is still free: nothing has left yet.
    still_in_time()

    def send_request(preflight: bool) -> tuple[str, Any]:
        return (
            "sendTransaction",
            [
                encoded,
                {
                    "encoding": "base64",
                    "skipPreflight": not preflight,
                    "preflightCommitment": state,
                    "maxRetries": 0,
                },
            ],
        )

    try:
        # The sizing simulation already proved the instructions run. It used a
        # zero price, though, so when a priority fee is attached let the node
        # check the final transaction (and its real fee) once more.
        priced = bool(price_instructions) or _SET_PRICE in present
        preflight = not skip_preflight and (not simulated or priced)
        yield send_request(preflight=preflight)
    except Exception as error:
        if _is_node_rejection(error):
            data = error.data if isinstance(error.data, dict) else {}  # type: ignore[attr-defined]
            if data.get("err") != "AlreadyProcessed":
                if data.get("err") is not None:
                    raise SimulationError(
                        data["err"], data.get("logs"), data.get("unitsConsumed")
                    ) from error
                raise
        # Otherwise the request may have reached the cluster even though no
        # answer came back (timeout, dropped connection, garbled reply), or
        # the node says these exact bytes were already processed. Either way
        # the signed bytes may be live: keep tracking this signature and never
        # sign a replacement.

    return (
        yield from _track_plan(
            signature,
            commitment=commitment,
            last_valid_block_height=last_valid_block_height,
            deadline=deadline,
            timeout=timeout,
            poll_interval=poll_interval,
            resend=send_request(preflight=False),
            rebroadcast_interval=rebroadcast_interval,
        )
    )


def transfer_sol_plan(
    sender: Keypair,
    recipient: PublicKey | str,
    *,
    sol: Decimal | int | float | str | None = None,
    lamports: int | None = None,
    memo: str | None = None,
    **send_options: Any,
) -> _Plan:
    """Request plan behind ``Client.transfer_sol``."""
    sender = _signer(sender, "sender")
    recipient_key = _key(recipient, "recipient")
    amount = resolve_lamports(sol=sol, lamports=lamports)
    instructions = [transfer(sender.public_key, recipient_key, amount)]
    if memo:
        instructions.append(create_memo(memo, [sender.public_key]))
    return (yield from send_instructions_plan(instructions, [sender], **send_options))


def _account_data(value: dict[str, Any]) -> bytes:
    data = value["data"]
    return base64.b64decode(data[0] if isinstance(data, list) else data)


def _owner_can_change(program_id: PublicKey) -> bool:
    """Whether an associated account's owner could be changed after our check.

    Classic token accounts allow it; Token-2022 associated accounts are created
    with an immutable owner. Where it is possible, the idempotent create
    instruction is included even for an existing account: the Associated Token
    Program then verifies the owner and mint inside the same transaction, so a
    change made between our read and execution fails instead of paying a
    stranger.
    """
    from .token import TOKEN_PROGRAM_ID

    return program_id == TOKEN_PROGRAM_ID


def _require_plain_amounts(mint_state: Any, mint: PublicKey) -> None:
    """Refuse ``amount=`` for mints whose displayed amount is rescaled."""
    from .token import TokenExtensionType

    for rescaled, label in (
        (TokenExtensionType.SCALED_UI_AMOUNT, "scaled UI amount"),
        (TokenExtensionType.INTEREST_BEARING_CONFIG, "interest-bearing"),
    ):
        if mint_state.has_extension(rescaled):
            raise ValueError(
                f"Mint {mint} uses the {label} extension, so a displayed "
                "amount is not simply base units / 10**decimals. Pass "
                "base_units= (raw units) to say exactly how much."
            )


def _resolve_destination(
    recipient: PublicKey,
    recipient_info: dict[str, Any] | None,
    mint: PublicKey,
    program_id: PublicKey,
    allow_owner_off_curve: bool,
) -> tuple[PublicKey, bool]:
    """Where tokens for ``recipient`` go: ``(token account, given directly?)``.

    A recipient owned by a token program is either a usable token account for
    this mint or an error. It is never treated as a wallet, which would strand
    funds in an account nested under another token account.
    """
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        TokenAccountState,
        get_associated_token_address,
        parse_token_account,
    )

    if recipient_info is not None and PublicKey(recipient_info["owner"]) in (
        TOKEN_PROGRAM_ID,
        TOKEN_2022_PROGRAM_ID,
    ):
        if PublicKey(recipient_info["owner"]) != program_id:
            raise ValueError(
                f"{recipient} is an account of the other token program "
                f"({recipient_info['owner']}); mint {mint} belongs to "
                f"{program_id}. Pass the recipient's wallet address."
            )
        try:
            account = parse_token_account(_account_data(recipient_info), program_id)
        except ValueError:
            raise ValueError(
                f"{recipient} is owned by the token program but is not a token "
                "account (it may be a mint or a multisig). Pass the "
                "recipient's wallet address."
            ) from None
        if account.mint != mint:
            raise ValueError(
                f"{recipient} is a token account for a different mint "
                f"({account.mint}). Pass the recipient's wallet address instead."
            )
        if account.state == TokenAccountState.FROZEN:
            raise ValueError(f"The recipient token account {recipient} is frozen.")
        return recipient, True
    if not recipient.is_on_curve() and not allow_owner_off_curve:
        raise ValueError(
            f"{recipient} is not a wallet address: it is off the Ed25519 curve, "
            "as program-derived addresses and token account addresses are. If "
            "it is a token account that does not exist yet, pass its owner's "
            "wallet address instead. If the owner really is a program address, "
            "pass allow_owner_off_curve=True."
        )
    return get_associated_token_address(recipient, mint, program_id), False


def _check_associated_account(
    address: PublicKey,
    info: dict[str, Any],
    owner: PublicKey,
    mint: PublicKey,
    program_id: PublicKey,
) -> None:
    """Refuse an existing associated token account that changed hands.

    The address is right by derivation, but a classic token account's
    authority can be reassigned, so check it still belongs to ``owner``.
    """
    from .token import TokenAccountState, parse_token_account

    try:
        account = parse_token_account(_account_data(info), program_id)
    except ValueError:
        raise ValueError(
            f"The recipient's associated token account {address} exists but is "
            "not a valid token account."
        ) from None
    if (
        PublicKey(info["owner"]) != program_id
        or account.mint != mint
        or account.owner != owner
    ):
        raise ValueError(
            f"The recipient's associated token account {address} is controlled "
            f"by {account.owner}, not by {owner}. Refusing to send to it."
        )
    if account.state == TokenAccountState.FROZEN:
        raise ValueError(f"The recipient's token account {address} is frozen.")


def transfer_token_plan(
    sender: Keypair,
    recipient: PublicKey | str,
    mint: PublicKey | str,
    *,
    amount: Decimal | int | float | str | None = None,
    base_units: int | None = None,
    create_recipient_account: bool = True,
    allow_owner_off_curve: bool = False,
    memo: str | None = None,
    **send_options: Any,
) -> _Plan:
    """Request plan behind ``Client.transfer_token``."""
    send_options.setdefault("_started", time.monotonic())
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        TokenAccountState,
        TokenExtensionType,
        create_associated_token_account,
        get_associated_token_address,
        parse_mint,
        parse_token_account,
        token_amount_to_base_units,
        transfer_checked,
    )

    token_programs = (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)
    sender = _signer(sender, "sender")
    recipient_key = _key(recipient, "recipient")
    mint_key = _key(mint, "mint")
    if (amount is None) == (base_units is None):
        raise ValueError(
            "Pass exactly one of amount= (whole tokens, e.g. amount='2.5') or "
            "base_units= (integer raw units)"
        )
    _check_commitment(send_options.get("commitment", "confirmed"))
    commitment = _state_commitment(send_options.get("commitment", "confirmed"))

    def fetch(addresses: list[PublicKey]) -> tuple[str, Any]:
        return (
            "getMultipleAccounts",
            [
                [str(address) for address in addresses],
                {"encoding": "base64", "commitment": commitment},
            ],
        )

    mint_info, recipient_info = (yield fetch([mint_key, recipient_key]))["value"]
    if mint_info is None:
        raise ValueError(
            f"Mint {mint_key} does not exist on this cluster. Check the mint "
            "address and that the client points at the right cluster."
        )
    program_id = PublicKey(mint_info["owner"])
    if program_id not in token_programs:
        raise ValueError(
            f"{mint_key} is not a token mint: it is owned by {program_id}, not "
            "the SPL Token or Token-2022 program."
        )
    mint_state = parse_mint(_account_data(mint_info), program_id)
    for blocked, reason in (
        (TokenExtensionType.NON_TRANSFERABLE, "is non-transferable (soulbound)"),
        (
            TokenExtensionType.TRANSFER_HOOK,
            "uses a transfer hook, which needs extra accounts that this helper "
            "does not resolve; build the instruction with solathon.token instead",
        ),
    ):
        if mint_state.has_extension(blocked):
            raise ValueError(f"Mint {mint_key} {reason}.")
    if base_units is None:
        _require_plain_amounts(mint_state, mint_key)
        base_units = token_amount_to_base_units(amount, mint_state.decimals)  # type: ignore[arg-type]
    if isinstance(base_units, bool) or not isinstance(base_units, int):
        raise TypeError("base_units must be an integer; use amount= for decimals")
    if not 0 < base_units <= _U64_MAX:
        raise ValueError("the amount must be greater than zero")

    source = get_associated_token_address(sender.public_key, mint_key, program_id)

    destination, recipient_is_token_account = _resolve_destination(
        recipient_key, recipient_info, mint_key, program_id, allow_owner_off_curve
    )

    source_info, destination_info = (yield fetch([source, destination]))["value"]
    if source_info is None:
        raise ValueError(
            f"The sender {sender.public_key} has no token account for mint "
            f"{mint_key}, so there is nothing to send."
        )
    source_account = parse_token_account(_account_data(source_info), program_id)
    if source_account.state == TokenAccountState.FROZEN:
        raise ValueError(f"The sender's token account {source} is frozen.")
    if source_account.owner != sender.public_key:
        raise ValueError(
            f"The sender's associated token account {source} is controlled by "
            f"{source_account.owner}, not by the sender."
        )
    if source_account.amount < base_units:
        raise ValueError(
            "Insufficient token balance: the sender holds "
            f"{_scale(source_account.amount, mint_state.decimals):f} but the "
            f"transfer needs {_scale(base_units, mint_state.decimals):f} "
            f"(mint {mint_key})."
        )
    needs_account = False
    if not recipient_is_token_account:
        if destination_info is None:
            if not create_recipient_account:
                raise ValueError(
                    f"The recipient has no token account for mint {mint_key}. "
                    "Pass create_recipient_account=True to create it (the "
                    "sender pays about 0.002 SOL of rent)."
                )
            needs_account = True
        else:
            _check_associated_account(
                destination, destination_info, recipient_key, mint_key, program_id
            )
            needs_account = _owner_can_change(program_id) and create_recipient_account

    instructions: list[Instruction] = []
    if needs_account:
        instructions.append(
            create_associated_token_account(
                sender.public_key,
                recipient_key,
                mint_key,
                token_program_id=program_id,
                idempotent=True,
            )
        )
    if memo:
        # Before the transfer, so accounts that require a memo accept it.
        instructions.append(create_memo(memo, [sender.public_key]))
    instructions.append(
        transfer_checked(
            source,
            mint_key,
            destination,
            sender.public_key,
            base_units,
            mint_state.decimals,
            token_program_id=program_id,
        )
    )
    return (yield from send_instructions_plan(instructions, [sender], **send_options))


@dataclass(frozen=True, slots=True)
class CreatedToken:
    """Result of ``Client.create_token``.

    Attributes:
        mint: The new token's mint address.
        signature: Signature of the transaction that created it.
        decimals: The mint's decimals.
        program_id: ``TOKEN_PROGRAM_ID`` or ``TOKEN_2022_PROGRAM_ID``.
    """

    mint: PublicKey
    signature: str
    decimals: int
    program_id: PublicKey

    def to_dict(self) -> dict[str, Any]:
        """A JSON-serializable view."""
        return {
            "mint": str(self.mint),
            "signature": self.signature,
            "decimals": self.decimals,
            "program_id": str(self.program_id),
        }


def create_token_plan(
    payer: Keypair,
    *,
    decimals: int,
    mint: Keypair | None = None,
    mint_authority: PublicKey | str | Keypair | None = None,
    freeze_authority: PublicKey | str | Keypair | None = None,
    token_2022: bool = False,
    name: str | None = None,
    symbol: str | None = None,
    uri: str = "",
    transfer_fee_basis_points: int | None = None,
    max_transfer_fee: int | None = None,
    **send_options: Any,
) -> _Plan:
    """Request plan behind ``Client.create_token``."""
    send_options.setdefault("_started", time.monotonic())
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        TokenExtensionType,
        get_mint_len,
        initialize_metadata_pointer,
        initialize_mint2,
        initialize_token_metadata,
        initialize_transfer_fee_config,
    )

    payer = _signer(payer, "payer")
    mint_keypair = _signer(mint, "mint") if mint is not None else Keypair()
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise TypeError("decimals must be an integer from 0 to 9, for example 6")
    if not 0 <= decimals <= 9:
        raise ValueError(
            "decimals must be from 0 to 9 (6 is common for currencies, 0 for "
            "indivisible items)"
        )
    authority = payer if mint_authority is None else mint_authority
    authority_key = _key(authority, "mint_authority")
    freeze_key = (
        None if freeze_authority is None else _key(freeze_authority, "freeze_authority")
    )
    with_metadata = name is not None or symbol is not None or bool(uri)
    with_fee = transfer_fee_basis_points is not None or max_transfer_fee is not None
    if with_metadata and not (name and symbol):
        raise ValueError(
            "Token metadata needs both name= and symbol= (uri is optional)"
        )
    if with_fee:
        if transfer_fee_basis_points is None or max_transfer_fee is None:
            raise ValueError(
                "A transfer fee needs both transfer_fee_basis_points= (100 = 1%) "
                "and max_transfer_fee= (cap per transfer, in base units)"
            )
        for label, value, top in (
            ("transfer_fee_basis_points", transfer_fee_basis_points, 10_000),
            ("max_transfer_fee", max_transfer_fee, _U64_MAX),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{label} must be an integer")
            if not 0 <= value <= top:
                raise ValueError(f"{label} must be from 0 to {top}")
    # Metadata and transfer fees are Token-2022 extensions.
    program_id = (
        TOKEN_2022_PROGRAM_ID
        if token_2022 or with_metadata or with_fee
        else TOKEN_PROGRAM_ID
    )
    signers = [payer, mint_keypair]
    if with_metadata:
        # The metadata instruction must be signed by the mint authority.
        if isinstance(authority, Keypair):
            if all(authority.public_key != known.public_key for known in signers):
                signers.append(authority)
        else:
            raise ValueError(
                "Creating a token with a name and symbol needs the mint "
                "authority's signature: pass mint_authority as a Keypair, or "
                "leave it out so the payer is the authority."
            )
    _check_commitment(send_options.get("commitment", "confirmed"))

    extensions: list[Any] = []
    if with_fee:
        extensions.append(TokenExtensionType.TRANSFER_FEE_CONFIG)
    if with_metadata:
        extensions.append(TokenExtensionType.METADATA_POINTER)
    space = get_mint_len(extensions)
    funded_space = space
    if with_metadata:
        # The metadata is stored in the mint account itself, which the program
        # grows when it is written: pay rent for the final size up front.
        # TLV header (4) + update authority (32) + mint (32) + three
        # length-prefixed strings + an empty additional-fields list (4).
        # get_mint_len also applies the program's padding rule for sizes that
        # would collide with a multisig account.
        metadata_size = 4 + 64 + 4 + 12
        metadata_size += sum(len(text.encode()) for text in (name, symbol, uri))  # type: ignore[union-attr]
        funded_space = get_mint_len(extensions, variable_len_bytes=metadata_size)
    rent = yield ("getMinimumBalanceForRentExemption", [funded_space])
    rent = rent["value"] if isinstance(rent, dict) else rent
    if isinstance(rent, bool) or not isinstance(rent, int) or rent <= 0:
        raise RPCRequestError("RPC returned an invalid rent-exempt minimum")

    mint_key = mint_keypair.public_key
    instructions = [create_account(payer.public_key, mint_key, rent, space, program_id)]
    if with_fee:
        instructions.append(
            initialize_transfer_fee_config(
                mint_key,
                authority_key,
                authority_key,
                transfer_fee_basis_points,  # type: ignore[arg-type]
                max_transfer_fee,  # type: ignore[arg-type]
            )
        )
    if with_metadata:
        instructions.append(
            initialize_metadata_pointer(mint_key, authority_key, mint_key)
        )
    instructions.append(
        initialize_mint2(
            mint_key, decimals, authority_key, freeze_key, token_program_id=program_id
        )
    )
    if with_metadata:
        instructions.append(
            initialize_token_metadata(
                mint=mint_key,
                update_authority=authority_key,
                mint_authority=authority_key,
                name=name,  # type: ignore[arg-type]
                symbol=symbol,  # type: ignore[arg-type]
                uri=uri,
            )
        )
    signature = yield from send_instructions_plan(instructions, signers, **send_options)
    return CreatedToken(mint_key, signature, decimals, program_id)


def mint_tokens_plan(
    authority: Keypair,
    mint: PublicKey | str,
    recipient: PublicKey | str | Keypair | None = None,
    *,
    amount: Decimal | int | float | str | None = None,
    base_units: int | None = None,
    allow_owner_off_curve: bool = False,
    memo: str | None = None,
    **send_options: Any,
) -> _Plan:
    """Request plan behind ``Client.mint_tokens``."""
    send_options.setdefault("_started", time.monotonic())
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        create_associated_token_account,
        mint_to_checked,
        parse_mint,
        token_amount_to_base_units,
    )

    authority = _signer(authority, "authority")
    mint_key = _key(mint, "mint")
    recipient_key = (
        authority.public_key if recipient is None else _key(recipient, "recipient")
    )
    if (amount is None) == (base_units is None):
        raise ValueError(
            "Pass exactly one of amount= (whole tokens, e.g. amount='1000') or "
            "base_units= (integer raw units)"
        )
    _check_commitment(send_options.get("commitment", "confirmed"))
    commitment = _state_commitment(send_options.get("commitment", "confirmed"))

    def fetch(addresses: list[PublicKey]) -> tuple[str, Any]:
        return (
            "getMultipleAccounts",
            [
                [str(address) for address in addresses],
                {"encoding": "base64", "commitment": commitment},
            ],
        )

    mint_info, recipient_info = (yield fetch([mint_key, recipient_key]))["value"]
    if mint_info is None:
        raise ValueError(
            f"Mint {mint_key} does not exist on this cluster. Check the mint "
            "address and that the client points at the right cluster."
        )
    program_id = PublicKey(mint_info["owner"])
    if program_id not in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
        raise ValueError(
            f"{mint_key} is not a token mint: it is owned by {program_id}, not "
            "the SPL Token or Token-2022 program."
        )
    mint_state = parse_mint(_account_data(mint_info), program_id)
    if mint_state.mint_authority is None:
        raise ValueError(
            f"Mint {mint_key} has a fixed supply: its mint authority was removed."
        )
    if mint_state.mint_authority != authority.public_key:
        raise ValueError(
            f"{authority.public_key} is not the mint authority of {mint_key} "
            f"(it is {mint_state.mint_authority}), so it cannot mint."
        )
    if base_units is None:
        _require_plain_amounts(mint_state, mint_key)
        base_units = token_amount_to_base_units(amount, mint_state.decimals)  # type: ignore[arg-type]
    if isinstance(base_units, bool) or not isinstance(base_units, int):
        raise TypeError("base_units must be an integer; use amount= for decimals")
    if not 0 < base_units <= _U64_MAX - mint_state.supply:
        raise ValueError(
            "the amount must be greater than zero and keep the total supply "
            "within 2**64 - 1 base units"
        )
    destination, is_token_account = _resolve_destination(
        recipient_key, recipient_info, mint_key, program_id, allow_owner_off_curve
    )
    instructions: list[Instruction] = []
    if not is_token_account:
        (destination_info,) = (yield fetch([destination]))["value"]
        if destination_info is not None:
            _check_associated_account(
                destination, destination_info, recipient_key, mint_key, program_id
            )
        if destination_info is None or _owner_can_change(program_id):
            instructions.append(
                create_associated_token_account(
                    authority.public_key,
                    recipient_key,
                    mint_key,
                    token_program_id=program_id,
                    idempotent=True,
                )
            )
    if memo:
        instructions.append(create_memo(memo, [authority.public_key]))
    instructions.append(
        mint_to_checked(
            mint_key,
            destination,
            authority.public_key,
            base_units,
            mint_state.decimals,
            token_program_id=program_id,
        )
    )
    return (
        yield from send_instructions_plan(instructions, [authority], **send_options)
    )


def airdrop_plan(
    recipient: PublicKey | str | Keypair,
    *,
    sol: Decimal | int | float | str | None = None,
    lamports: int | None = None,
    commitment: Commitment = "confirmed",
    timeout: float = 60.0,
    poll_interval: float = 0.5,
) -> _Plan:
    """Request plan behind ``Client.airdrop``."""
    recipient_key = _key(recipient, "recipient")
    amount = resolve_lamports(sol=sol, lamports=lamports)
    _check_commitment(commitment)
    if not (
        isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0
    ):
        raise ValueError("timeout must be a positive number of seconds")
    deadline = time.monotonic() + timeout
    try:
        signature = yield (
            "requestAirdrop",
            [str(recipient_key), amount, {"commitment": _state_commitment(commitment)}],
        )
    except RPCRequestError as error:
        raise RPCRequestError(
            f"Airdrop request failed: {error}. Airdrops only exist on devnet, "
            "testnet and local validators, and the public devnet faucet is "
            "heavily rate limited: try a smaller amount, wait, or use "
            "https://faucet.solana.com.",
            code=error.code,
            data=error.data,
        ) from error
    except Exception as error:
        # No answer from the node at all: a connection problem, not a faucet
        # limit. A reply could have been lost, so do not promise it failed.
        raise RPCRequestError(
            f"Airdrop request did not complete ({_describe(error)}). "
            "Check the RPC URL and that the node is reachable."
        ) from error
    if not isinstance(signature, str):
        raise RPCRequestError("The faucet did not return a transaction signature")
    return (
        yield from _track_plan(
            signature,
            commitment=commitment,
            last_valid_block_height=None,
            deadline=deadline,
            timeout=timeout,
            poll_interval=poll_interval,
        )
    )


# --------------------------------------------------------------------------- #
# Balances
# --------------------------------------------------------------------------- #


def sol_balance_plan(
    owner: PublicKey | str | Keypair, commitment: Commitment | None = "confirmed"
) -> _Plan:
    """Request plan behind ``Client.get_sol_balance``."""
    result = yield (
        "getBalance",
        [str(_key(owner, "owner")), *_commitment_config(commitment)],
    )
    lamports = result["value"] if isinstance(result, dict) else result
    return _scale(int(lamports), 9)


def token_balance_plan(
    owner: PublicKey | str | Keypair,
    mint: PublicKey | str,
    commitment: Commitment | None = "confirmed",
) -> _Plan:
    """Request plan behind ``Client.get_token_balance``."""
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
        get_associated_token_address,
        parse_mint,
        parse_token_account,
    )

    owner_key = _key(owner, "owner")
    mint_key = _key(mint, "mint")
    config: dict[str, Any] = {"encoding": "base64"}
    if commitment is not None:
        _check_commitment(commitment)
        config["commitment"] = commitment
    candidates = {
        program_id: get_associated_token_address(owner_key, mint_key, program_id)
        for program_id in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)
    }
    mint_info, *account_infos = (
        yield (
            "getMultipleAccounts",
            [
                [str(mint_key), *(str(address) for address in candidates.values())],
                config,
            ],
        )
    )["value"]
    if mint_info is None:
        raise ValueError(
            f"Mint {mint_key} does not exist on this cluster. Check the mint "
            "address and that the client points at the right cluster."
        )
    program_id = PublicKey(mint_info["owner"])
    if program_id not in candidates:
        raise ValueError(f"{mint_key} is not a token mint (owner {program_id}).")
    mint_state = parse_mint(_account_data(mint_info), program_id)
    account_info = account_infos[list(candidates).index(program_id)]
    amount = 0
    if account_info is not None:
        account = parse_token_account(_account_data(account_info), program_id)
        if account.owner != owner_key or account.mint != mint_key:
            # The address matches by derivation, but the account was handed to
            # another authority: it is no longer this wallet's holding.
            account_info = None
        else:
            amount = account.amount
    return TokenBalance(
        mint=mint_key,
        token_account=candidates[program_id],
        owner=owner_key,
        amount=amount,
        decimals=mint_state.decimals,
        program_id=program_id,
        exists=account_info is not None,
    )


def token_balances_plan(
    owner: PublicKey | str | Keypair,
    commitment: Commitment | None = "confirmed",
    *,
    include_zero: bool = False,
) -> _Plan:
    """Request plan behind ``Client.get_token_balances``."""
    from .token import TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID

    owner_key = _key(owner, "owner")
    config: dict[str, Any] = {"encoding": "jsonParsed"}
    if commitment is not None:
        _check_commitment(commitment)
        config["commitment"] = commitment
    balances: list[TokenBalance] = []
    for program_id in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
        result = yield (
            "getTokenAccountsByOwner",
            [str(owner_key), {"programId": str(program_id)}, config],
        )
        for entry in result["value"]:
            info = entry["account"]["data"]["parsed"]["info"]
            token_amount = info["tokenAmount"]
            amount = int(token_amount["amount"])
            if amount == 0 and not include_zero:
                continue
            balances.append(
                TokenBalance(
                    mint=PublicKey(info["mint"]),
                    token_account=PublicKey(entry["pubkey"]),
                    owner=owner_key,
                    amount=amount,
                    decimals=int(token_amount["decimals"]),
                    program_id=program_id,
                )
            )
    balances.sort(key=lambda balance: (str(balance.mint), str(balance.token_account)))
    return balances
