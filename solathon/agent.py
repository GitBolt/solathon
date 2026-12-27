"""Ready-made Solana tools for LLM agents (function calling and MCP).

:class:`SolanaToolkit` wraps a :class:`solathon.Client` and exposes a small set
of well-described tools with JSON Schema inputs and JSON-serializable outputs.
It works with any model API that takes tool definitions, and it is what the
bundled MCP server (``solathon-mcp``) serves.

Read-only by default. Tools that sign transactions exist only when a wallet is
given *and* ``allow_transactions=True``. Even then every call is checked,
before anything is signed, against:

* the cluster (mainnet needs ``allow_mainnet=True``),
* a per-transfer SOL limit and a total SOL budget,
* per-mint token limits (a token can only be sent if you listed its mint),
* a cap on the number of transactions,
* an optional recipient allowlist and an optional approval callback.

Anthropic Messages API::

    from solathon import Client
    from solathon.agent import SolanaToolkit

    toolkit = SolanaToolkit(Client("https://api.mainnet-beta.solana.com"))
    response = anthropic_client.messages.create(
        model="claude-sonnet-5-6",
        max_tokens=1024,
        tools=toolkit.anthropic_tools(),
        messages=messages,
    )
    for block in response.content:
        if block.type == "tool_use":
            result_text = toolkit.run(block.name, block.input)   # JSON string

OpenAI-style function calling uses ``toolkit.openai_tools()`` the same way.
"""

from __future__ import annotations

import functools
import inspect
import json
import math
import threading
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Union, get_args, get_origin, get_type_hints

import httpx

from . import actions as _actions
from .publickey import PublicKey
from .utils import RPCRequestError, sol_to_lamport

if TYPE_CHECKING:
    from .client import Client
    from .keypair import Keypair

__all__ = ["SolanaToolkit", "ToolCall", "ToolError", "ToolSpec"]

MAINNET_GENESIS_HASH = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
DEVNET_GENESIS_HASH = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"
TESTNET_GENESIS_HASH = "4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY"
_CLUSTERS = {
    MAINNET_GENESIS_HASH: "mainnet-beta",
    DEVNET_GENESIS_HASH: "devnet",
    TESTNET_GENESIS_HASH: "testnet",
}
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}
_LAMPORTS_PER_SIGNATURE = 5_000


def _rent_exempt_minimum(space: int) -> int:
    return (space + 128) * 6960


def _ata_space(mint_state: Any) -> int:
    from .token import (
        TOKEN_2022_PROGRAM_ID,
        TOKEN_ACCOUNT_BASE_SIZE,
        TokenExtensionType,
        get_account_len,
    )

    if mint_state.program_id != TOKEN_2022_PROGRAM_ID:
        return TOKEN_ACCOUNT_BASE_SIZE
    extensions = [TokenExtensionType.IMMUTABLE_OWNER]
    for mint_ext, account_ext in (
        (
            TokenExtensionType.TRANSFER_FEE_CONFIG,
            TokenExtensionType.TRANSFER_FEE_AMOUNT,
        ),
        (
            TokenExtensionType.NON_TRANSFERABLE,
            TokenExtensionType.NON_TRANSFERABLE_ACCOUNT,
        ),
        (
            TokenExtensionType.TRANSFER_HOOK,
            TokenExtensionType.TRANSFER_HOOK_ACCOUNT,
        ),
        (
            TokenExtensionType.CONFIDENTIAL_TRANSFER_MINT,
            TokenExtensionType.CONFIDENTIAL_TRANSFER_ACCOUNT,
        ),
    ):
        if mint_state.has_extension(mint_ext):
            extensions.append(account_ext)
    return get_account_len(extensions)


class ToolError(Exception):
    """A tool call was refused or failed in a way the model can act on."""


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """One tool: its name, description, JSON Schema, and whether it can spend."""

    name: str
    description: str
    input_schema: dict[str, Any]
    writes: bool


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A state-changing call, passed to the ``approve`` callback before it runs."""

    name: str
    arguments: dict[str, Any]
    summary: str


def _tool(
    *, writes: bool = False
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def mark(function: Callable[..., Any]) -> Callable[..., Any]:
        if not writes:
            function.__solathon_tool__ = False  # type: ignore[attr-defined]
            return function

        @functools.wraps(function)
        def one_at_a_time(self: SolanaToolkit, *args: Any, **kwargs: Any) -> Any:
            # Limits are checked and then used up; two calls doing that at
            # once could both fit inside the same remaining budget.
            with self._lock:
                return function(self, *args, **kwargs)

        one_at_a_time.__solathon_tool__ = True  # type: ignore[attr-defined]
        return one_at_a_time

    return mark


def _schema(function: Callable[..., Any]) -> tuple[str, dict[str, Any]]:
    """Derive (description, JSON Schema) from a method's signature and docstring."""
    doc = inspect.getdoc(function) or ""
    head, _, args_text = doc.partition("Args:")
    descriptions: dict[str, str] = {}
    current = ""
    for line in args_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        name, separator, text = stripped.partition(":")
        if separator and name.isidentifier() and not line.startswith(" " * 8):
            current = name
            descriptions[current] = text.strip()
        elif current:
            descriptions[current] += f" {stripped}"
    hints = get_type_hints(function)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, parameter in inspect.signature(function).parameters.items():
        if name == "self":
            continue
        annotation = hints.get(name, str)
        if get_origin(annotation) in (Union, types.UnionType):
            annotation = next(
                arg for arg in get_args(annotation) if arg is not type(None)
            )
        properties[name] = {
            "type": _JSON_TYPES.get(annotation, "string"),
            "description": descriptions.get(name, ""),
        }
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
        elif parameter.default is not None:
            properties[name]["default"] = parameter.default
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return " ".join(head.split()), schema


class SolanaToolkit:
    """Solana tools for an LLM agent, backed by a synchronous client.

    Args:
        client: A :class:`solathon.Client` for the cluster to use.
        wallet: Keypair the agent acts as. Optional for read-only use; when
            given, tools default their ``address`` argument to it.
        allow_transactions: Expose the tools that sign and send transactions
            (``transfer_sol``, ``transfer_token``, ``create_token``,
            ``mint_tokens``, ``request_airdrop``). Requires ``wallet``. Off by
            default.
        allow_mainnet: Let those tools run on mainnet-beta. Off by default, so
            an agent can only spend test funds until you opt in.
        max_sol_per_transfer: Largest SOL amount one ``transfer_sol`` call may
            send. Calls above it are refused before signing.
        max_sol_total: Total SOL all ``transfer_sol`` calls of this toolkit
            may send together. Also acts as the default cap for
            ``max_fee_and_rent_sol`` when ``max_fee_and_rent_sol`` is ``None``.
        max_fee_and_rent_sol: Total SOL this toolkit may spend on transaction
            fees and rent for created accounts (such as new mints or associated
            token accounts). Defaults to ``max_sol_total`` when ``None``.
        token_limits: Mints the agent may send or mint, each with the largest
            amount (whole tokens) per call, e.g. ``{"EPjF...Dt1v": "25"}``.
            ``transfer_token`` refuses every mint that is not listed.
            ``mint_tokens`` does too, except for tokens the agent created
            itself with ``create_token`` during this toolkit's lifetime.
        max_transactions: How many state-changing calls this toolkit may make
            in total.
        allowed_recipients: If given, transfers and mints may only go to these
            addresses (the agent's own wallet is always allowed as the
            recipient of a mint). An empty list allows none.
        approve: Optional callback receiving a :class:`ToolCall` before every
            state-changing call. Return exactly ``True`` to proceed; anything
            else, or an exception, refuses the call. Use it to put a person
            in the loop.

    State-changing tools run one at a time, so the limits also hold when tool
    calls arrive concurrently from several threads.

    Example:
        >>> toolkit = SolanaToolkit(Client("https://api.devnet.solana.com"))
        >>> [tool.name for tool in toolkit.tools][:3]
        ['get_wallet_address', 'get_network_status', 'get_sol_balance']
        >>> toolkit.call("validate_address", {"address": "11111111111111111111111111111111"})
        {'valid': True, 'address': '11111111111111111111111111111111', 'on_curve': False}
    """

    def __init__(
        self,
        client: Client,
        wallet: Keypair | None = None,
        *,
        allow_transactions: bool = False,
        allow_mainnet: bool = False,
        max_sol_per_transfer: Decimal | int | float | str = "0.1",
        max_sol_total: Decimal | int | float | str = "1",
        max_fee_and_rent_sol: Decimal | int | float | str | None = None,
        token_limits: Mapping[str, Decimal | int | float | str] | None = None,
        max_transactions: int = 25,
        allowed_recipients: Iterable[PublicKey | str] | None = None,
        approve: Callable[[ToolCall], bool] | None = None,
    ) -> None:
        if allow_transactions and wallet is None:
            raise ValueError(
                "allow_transactions=True needs a wallet Keypair to sign with"
            )
        self.client = client
        self.wallet = wallet
        self.allow_transactions = allow_transactions
        self.allow_mainnet = allow_mainnet
        self.max_lamports_per_transfer = sol_to_lamport(max_sol_per_transfer)
        self.max_lamports_total = sol_to_lamport(max_sol_total)
        self.max_fee_and_rent_lamports = (
            self.max_lamports_total
            if max_fee_and_rent_sol is None
            else sol_to_lamport(max_fee_and_rent_sol)
        )
        if isinstance(max_transactions, bool) or not isinstance(max_transactions, int):
            raise TypeError("max_transactions must be an integer")
        self.max_transactions = max_transactions
        self.lamports_sent = 0
        self.fee_and_rent_lamports_spent = 0
        self.transactions_sent = 0
        self.allowed_recipients = (
            None
            if allowed_recipients is None
            else {str(PublicKey(str(value))) for value in allowed_recipients}
        )
        self.token_limits: dict[str, Decimal] = {}
        for mint, limit in (token_limits or {}).items():
            try:
                value = Decimal(str(limit))
            except ArithmeticError as error:
                raise ValueError(
                    f"token_limits[{mint}] must be a number, got {limit!r}"
                ) from error
            if not value.is_finite() or value < 0:
                raise ValueError(
                    f"token_limits[{mint}] must be a finite amount of zero or "
                    f"more, got {limit!r}"
                )
            self.token_limits[str(PublicKey(str(mint)))] = value
        self.approve = approve
        self._cluster: str | None = None
        self._created_mints: set[str] = set()
        self._lock = threading.RLock()
        self._methods: dict[str, Callable[..., Any]] = {}
        self.tools: list[ToolSpec] = []
        for name, member in type(self).__dict__.items():
            writes = getattr(member, "__solathon_tool__", None)
            if writes is None or (writes and not allow_transactions):
                continue
            description, schema = _schema(member)
            self.tools.append(ToolSpec(name, description, schema, writes))
            self._methods[name] = getattr(self, name)

    # ------------------------------------------------------------------ #
    # Tool definitions for model APIs
    # ------------------------------------------------------------------ #

    def anthropic_tools(self) -> list[dict[str, Any]]:
        """Tool definitions for the Anthropic Messages API ``tools`` parameter."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in self.tools
        ]

    def openai_tools(self) -> list[dict[str, Any]]:
        """Tool definitions in the OpenAI function-calling format."""
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                },
            }
            for tool in self.tools
        ]

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Run a tool and return its JSON-serializable result.

        Raises:
            ToolError: Unknown tool, bad arguments, a refused action, or a
                failure the model can act on. The message is safe to show it.
        """
        method = self._methods.get(name)
        if method is None:
            raise ToolError(
                f"Unknown tool {name!r}. Available tools: "
                f"{', '.join(tool.name for tool in self.tools)}"
            )
        if arguments is not None and not isinstance(arguments, Mapping):
            raise ToolError(f"Bad arguments for {name}: expected an object/mapping")
        arguments = {} if arguments is None else dict(arguments)
        if any(not isinstance(key, str) for key in arguments):
            raise ToolError(f"Bad arguments for {name}: argument names must be strings")
        spec = next(tool for tool in self.tools if tool.name == name)
        properties = spec.input_schema["properties"]
        required_set = set(spec.input_schema.get("required", ()))
        unknown = sorted(set(arguments) - set(properties))
        missing = sorted(required_set - set(arguments))
        if unknown or missing:
            raise ToolError(
                f"Bad arguments for {name}:"
                + (f" unknown {unknown};" if unknown else "")
                + (f" missing {missing};" if missing else "")
                + f" expected {sorted(properties)}"
            )
        for arg_name, value in arguments.items():
            prop_schema = properties[arg_name]
            expected_type = prop_schema["type"]
            if value is None:
                if arg_name in required_set or "default" in prop_schema:
                    raise ToolError(
                        f"Bad arguments for {name}: {arg_name} cannot be null"
                    )
                continue
            valid = (
                isinstance(value, str)
                if expected_type == "string"
                else type(value) is int
                if expected_type == "integer"
                else (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                )
                if expected_type == "number"
                else isinstance(value, bool)
                if expected_type == "boolean"
                else False
            )
            if not valid:
                raise ToolError(
                    f"Bad arguments for {name}: {arg_name} must be {expected_type}"
                )
        try:
            return method(**arguments)
        except ToolError:
            raise
        except (ValueError, TypeError, RPCRequestError) as error:
            raise ToolError(str(error)) from error
        except httpx.HTTPStatusError as error:
            # Not str(error): it contains the RPC URL, which may hold an API key.
            status = error.response.status_code
            advice = (
                "The RPC endpoint is rate limiting requests. Wait and try again."
                if status == 429
                else "Check the RPC URL and its API key."
            )
            raise ToolError(
                f"The RPC endpoint answered HTTP {status}. {advice}"
            ) from error
        except httpx.HTTPError as error:
            raise ToolError(
                f"Could not reach the RPC endpoint ({type(error).__name__}). "
                "Nothing can be concluded about a transaction that was being "
                "sent; check its signature before sending again."
                if spec.writes
                else f"Could not reach the RPC endpoint ({type(error).__name__}). "
                "Try again."
            ) from error
        except Exception as error:
            # Never the exception's own text: it was not written for a model
            # and could carry an endpoint URL or other details.
            raise ToolError(
                f"The tool failed unexpectedly ({type(error).__name__})."
            ) from error

    def run(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        """Run a tool and always return a JSON string, errors included.

        Suitable as the content of a tool result: failures come back as
        ``{"error": "..."}`` so the model can read them and try again.
        """
        try:
            return json.dumps(self.call(name, arguments), default=str)
        except ToolError as error:
            return json.dumps({"error": str(error)})

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _rpc(self, method: str, params: list[Any]) -> Any:
        return _actions._unwrap(
            self.client, self.client.build_and_send_request(method, params)
        )

    def _address(self, address: str | None) -> PublicKey:
        if address:
            try:
                return PublicKey(address)
            except ValueError as error:
                raise ToolError(f"{address!r} is not a valid Solana address") from error
        if self.wallet is None:
            raise ToolError("No wallet is configured, so an address is required")
        return self.wallet.public_key

    def _cluster_name(self, *, refresh: bool = False) -> str:
        if self._cluster is None or refresh:
            genesis = self._rpc("getGenesisHash", [])
            if not isinstance(genesis, str) or not genesis:
                raise ToolError("The RPC endpoint did not say which cluster it serves")
            self._cluster = _CLUSTERS.get(genesis, f"custom ({genesis})")
        return self._cluster

    def _sol(self, lamports: int) -> str:
        """Lamports as an exact SOL figure, whatever the decimal context is."""
        return f"{_actions._scale(lamports, 9).normalize(_actions._EXACT):f}"

    def _authorize(
        self,
        name: str,
        arguments: dict[str, Any],
        summary: str,
        *,
        lamports: int = 0,
        fee_and_rent_lamports: int = 0,
    ) -> None:
        """Check every limit, ask for approval, then use up the budget.

        Runs while the toolkit's lock is held, so the checks and the
        bookkeeping are one step. The budget is used up before anything is
        sent: a transaction whose outcome is unknown may still land.
        """
        if not self.allow_transactions or self.wallet is None:
            raise ToolError("This toolkit is read-only: transactions are disabled")
        # Asked again for every transaction: the endpoint behind a client can
        # change, and a cached answer must not outlive it.
        cluster = self._cluster_name(refresh=True)
        if cluster == "mainnet-beta" and not self.allow_mainnet:
            raise ToolError(
                "Refused: transactions on mainnet-beta are disabled for this "
                "agent. Its operator must enable them explicitly."
            )
        if self.transactions_sent >= self.max_transactions:
            raise ToolError(
                f"Refused: this agent has used all {self.max_transactions} "
                "transactions it is allowed to send"
            )
        if lamports > self.max_lamports_total - self.lamports_sent:
            raise ToolError(
                "Refused: the amount is above what is left of this agent's "
                "total budget "
                f"({self._sol(self.max_lamports_total - self.lamports_sent)} SOL)"
            )
        remaining_fee_and_rent = (
            self.max_fee_and_rent_lamports - self.fee_and_rent_lamports_spent
        )
        if fee_and_rent_lamports > remaining_fee_and_rent:
            raise ToolError(
                "Refused: estimated network fee and rent "
                f"({self._sol(fee_and_rent_lamports)} SOL) exceed what is left "
                "of this agent's fee and rent budget "
                f"({self._sol(remaining_fee_and_rent)} SOL)"
            )
        recipient = arguments.get("recipient")
        if (
            recipient is not None
            and self.allowed_recipients is not None
            and str(PublicKey(recipient)) not in self.allowed_recipients
            and not (
                name == "mint_tokens"
                and str(PublicKey(recipient)) == str(self.wallet.public_key)
            )
        ):
            raise ToolError(f"Recipient {recipient} is not on the allowed list")
        if self.approve is not None:
            try:
                decision = self.approve(ToolCall(name, dict(arguments), summary))
            except Exception as error:
                raise ToolError(
                    "Not approved: the approval step failed "
                    f"({type(error).__name__}), so nothing was done."
                ) from error
            if inspect.isawaitable(decision):
                if inspect.iscoroutine(decision):
                    decision.close()
                raise ToolError(
                    "Not approved: the approval callback is asynchronous, which "
                    "this toolkit cannot wait for, so nothing was done."
                )
            if decision is not True:
                raise ToolError(f"Not approved: {summary}")
        self.transactions_sent += 1
        self.lamports_sent += lamports
        self.fee_and_rent_lamports_spent += fee_and_rent_lamports

    def _prepare_token_destination(
        self, name: str, mint_key: PublicKey, recipient_key: PublicKey
    ) -> int:
        """Validate recipient token-account controller & return estimated fee+rent."""
        if self.wallet is None:
            raise ToolError("This toolkit is read-only: transactions are disabled")
        if (
            self.allowed_recipients is not None
            and str(recipient_key) not in self.allowed_recipients
            and not (name == "mint_tokens" and recipient_key == self.wallet.public_key)
        ):
            raise ToolError(f"Recipient {recipient_key} is not on the allowed list")

        from .token import (
            TOKEN_2022_PROGRAM_ID,
            TOKEN_PROGRAM_ID,
            TokenExtensionType,
            get_associated_token_address,
            parse_mint,
            parse_token_account,
        )

        mint_info, recipient_info = self._rpc(
            "getMultipleAccounts",
            [
                [str(mint_key), str(recipient_key)],
                {"encoding": "base64", "commitment": "confirmed"},
            ],
        )["value"]
        if mint_info is None:
            raise ToolError(f"Mint {mint_key} does not exist on {self._cluster_name()}")
        program_id = PublicKey(mint_info["owner"])
        if program_id not in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
            raise ToolError(
                f"{mint_key} is not a token mint: it is owned by {program_id}"
            )
        mint_state = parse_mint(_actions._account_data(mint_info), program_id)

        needs_ata_rent = False
        if recipient_info is not None and PublicKey(recipient_info["owner"]) in (
            TOKEN_PROGRAM_ID,
            TOKEN_2022_PROGRAM_ID,
        ):
            recipient_program = PublicKey(recipient_info["owner"])
            if recipient_program != program_id:
                raise ToolError(
                    f"{recipient_key} is an account of the other token program "
                    f"({recipient_program}); mint {mint_key} belongs to "
                    f"{program_id}. Pass the recipient's wallet address."
                )
            try:
                token_acct = parse_token_account(
                    _actions._account_data(recipient_info), recipient_program
                )
            except ValueError:
                raise ToolError(
                    f"{recipient_key} is owned by the token program but is not a "
                    "valid token account. Pass the recipient's wallet address."
                ) from None
            if token_acct.mint != mint_key:
                raise ToolError(
                    f"{recipient_key} is a token account for a different mint "
                    f"({token_acct.mint}). Pass the recipient's wallet address instead."
                )
            if self.allowed_recipients is not None:
                owner_allowed = str(token_acct.owner) in self.allowed_recipients or (
                    name == "mint_tokens" and token_acct.owner == self.wallet.public_key
                )
                if not owner_allowed:
                    raise ToolError(
                        f"Token account {recipient_key} is controlled by "
                        f"{token_acct.owner}, which is not on the allowed list"
                    )
                if (
                    recipient_program == TOKEN_PROGRAM_ID
                    or not token_acct.has_extension(TokenExtensionType.IMMUTABLE_OWNER)
                ):
                    raise ToolError(
                        f"Direct token-account recipient {recipient_key} does not "
                        "have an immutable owner; pass the controlling wallet "
                        f"{token_acct.owner} instead when allowed_recipients is set"
                    )
        else:
            if not recipient_key.is_on_curve():
                raise ToolError(
                    f"{recipient_key} is not a wallet address: it is off the "
                    "Ed25519 curve. Pass the controlling wallet address."
                )
            ata = get_associated_token_address(recipient_key, mint_key, program_id)
            (ata_info,) = self._rpc(
                "getMultipleAccounts",
                [[str(ata)], {"encoding": "base64", "commitment": "confirmed"}],
            )["value"]
            if ata_info is not None:
                if PublicKey(ata_info["owner"]) != program_id:
                    raise ToolError(
                        f"The recipient's associated token account {ata} is owned "
                        f"by {ata_info['owner']}, not by {program_id}."
                    )
                try:
                    ata_acct = parse_token_account(
                        _actions._account_data(ata_info), program_id
                    )
                except ValueError:
                    raise ToolError(
                        f"The recipient's associated token account {ata} exists "
                        "but is not a valid token account."
                    ) from None
                if ata_acct.mint != mint_key or ata_acct.owner != recipient_key:
                    raise ToolError(
                        f"The recipient's associated token account {ata} is "
                        f"controlled by {ata_acct.owner}, not by {recipient_key}. "
                        "Refusing to send to it."
                    )
            needs_ata_rent = ata_info is None

        rent = _rent_exempt_minimum(_ata_space(mint_state)) if needs_ata_rent else 0
        return _LAMPORTS_PER_SIGNATURE + rent

    # ------------------------------------------------------------------ #
    # Read-only tools
    # ------------------------------------------------------------------ #

    @_tool()
    def get_wallet_address(self) -> dict[str, Any]:
        """Get the address of the wallet this agent acts as, and the cluster."""
        return {
            "address": None if self.wallet is None else str(self.wallet.public_key),
            "cluster": self._cluster_name(),
            "can_send_transactions": self.allow_transactions,
        }

    @_tool()
    def get_network_status(self) -> dict[str, Any]:
        """Get the cluster name, current slot, block height, epoch and node version."""
        epoch = self._rpc("getEpochInfo", [{"commitment": "confirmed"}])
        return {
            "cluster": self._cluster_name(),
            "slot": epoch["absoluteSlot"],
            "block_height": epoch["blockHeight"],
            "epoch": epoch["epoch"],
            "node_version": self._rpc("getVersion", []).get("solana-core"),
        }

    @_tool()
    def get_sol_balance(self, address: str | None = None) -> dict[str, Any]:
        """Get the SOL balance of an address.

        Args:
            address: Base58 address. Defaults to the agent's wallet.
        """
        owner = self._address(address)
        sol = self.client.get_sol_balance(owner)
        return {
            "address": str(owner),
            "sol": f"{sol:f}",
            "lamports": int(_actions._EXACT.scaleb(sol, 9)),
        }

    @_tool()
    def get_token_balance(
        self, mint: str, address: str | None = None
    ) -> dict[str, Any]:
        """Get an address's balance of one SPL token (classic or Token-2022).

        Args:
            mint: The token's mint address.
            address: Wallet address. Defaults to the agent's wallet.
        """
        return self.client.get_token_balance(self._address(address), mint).to_dict()

    @_tool()
    def get_token_balances(self, address: str | None = None) -> dict[str, Any]:
        """List every SPL token an address holds, with amounts and decimals.

        Args:
            address: Wallet address. Defaults to the agent's wallet.
        """
        owner = self._address(address)
        balances = self.client.get_token_balances(owner)
        return {
            "address": str(owner),
            "tokens": [balance.to_dict() for balance in balances],
        }

    @_tool()
    def get_token_info(self, mint: str) -> dict[str, Any]:
        """Get a token mint's decimals, supply, authorities, program and extensions.

        Args:
            mint: The token's mint address.
        """
        from .token import TokenExtensionType, parse_token_metadata

        mint_key = self._address(mint)
        state = self.client.get_token_mint(mint_key, commitment="confirmed")
        if state is None:
            raise ToolError(f"Mint {mint_key} does not exist on {self._cluster_name()}")
        info: dict[str, Any] = {
            "mint": str(mint_key),
            "decimals": state.decimals,
            "supply": str(state.supply),
            "ui_supply": f"{_actions._scale(state.supply, state.decimals):f}",
            "mint_authority": state.mint_authority and str(state.mint_authority),
            "freeze_authority": state.freeze_authority and str(state.freeze_authority),
            "program_id": str(state.program_id),
            "extensions": [],
        }
        for extension in state.extensions:
            try:
                info["extensions"].append(TokenExtensionType(extension.type_id).name)
            except ValueError:
                info["extensions"].append(f"UNKNOWN_{extension.type_id}")
        metadata = state.get_extension(TokenExtensionType.TOKEN_METADATA)
        if metadata is not None:
            try:
                parsed = parse_token_metadata(metadata)
                info.update(name=parsed.name, symbol=parsed.symbol, uri=parsed.uri)
            except ValueError:
                pass
        return info

    @_tool()
    def get_account_info(self, address: str) -> dict[str, Any]:
        """Describe an account: owner program, lamports, data size, and what it is.

        Args:
            address: Base58 account address.
        """
        key = self._address(address)
        value = self._rpc(
            "getAccountInfo",
            [str(key), {"encoding": "base64", "commitment": "confirmed"}],
        )["value"]
        if value is None:
            return {"address": str(key), "exists": False}
        owner = value["owner"]
        info = {
            "address": str(key),
            "exists": True,
            "owner_program": owner,
            "lamports": value["lamports"],
            "sol": self._sol(value["lamports"]),
            "executable": value["executable"],
            "data_length": len(_actions._account_data(value)),
            "kind": "program" if value["executable"] else "account",
        }
        from .token import TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID

        size = info["data_length"]
        if owner == "11111111111111111111111111111111":
            info["kind"] = "wallet" if size == 0 else "system_account"
        elif owner in (str(TOKEN_PROGRAM_ID), str(TOKEN_2022_PROGRAM_ID)):
            data = _actions._account_data(value)
            if size == 82 or (size > 165 and data[165] == 1):
                info["kind"] = "token_mint"
            elif size == 165 or (size > 165 and data[165] == 2):
                info["kind"] = "token_account"
            elif size == 355:
                info["kind"] = "token_multisig"
        return info

    @_tool()
    def get_recent_transactions(
        self, address: str | None = None, limit: int = 10
    ) -> dict[str, Any]:
        """List the most recent transaction signatures involving an address.

        Args:
            address: Base58 address. Defaults to the agent's wallet.
            limit: How many to return, 1 to 50, newest first.
        """
        if not 1 <= int(limit) <= 50:
            raise ToolError("limit must be between 1 and 50")
        key = self._address(address)
        entries = self._rpc(
            "getSignaturesForAddress",
            [str(key), {"limit": int(limit), "commitment": "confirmed"}],
        )
        return {
            "address": str(key),
            "transactions": [
                {
                    "signature": entry["signature"],
                    "slot": entry["slot"],
                    "block_time": entry.get("blockTime"),
                    # None when the node did not say; never assumed.
                    "succeeded": (entry["err"] is None) if "err" in entry else None,
                    "memo": entry.get("memo"),
                }
                for entry in entries
            ],
        }

    @_tool()
    def get_transaction(self, signature: str) -> dict[str, Any]:
        """Fetch a transaction and explain it: status, fee, instructions, balance changes.

        Args:
            signature: Base58 transaction signature.
        """
        from .decode import balance_changes, decode_transaction

        raw = self._rpc(
            "getTransaction",
            [
                signature,
                {
                    "encoding": "base64",
                    "commitment": "confirmed",
                    "maxSupportedTransactionVersion": 1,
                },
            ],
        )
        if raw is None:
            raise ToolError(
                f"Transaction {signature} was not found on {self._cluster_name()}. "
                "It may not be confirmed yet, or the node no longer stores it."
            )
        decoded = decode_transaction(raw)
        meta = raw.get("meta")
        known = isinstance(meta, dict) and "err" in meta
        meta = meta if isinstance(meta, dict) else {}
        result = decoded.to_dict()
        result.update(
            signature=signature,
            slot=raw.get("slot"),
            block_time=raw.get("blockTime"),
            # None when the node returned no execution result: do not read
            # that as success.
            succeeded=(meta["err"] is None) if known else None,
            error=meta.get("err"),
            fee_lamports=meta.get("fee"),
            summary=decoded.summary(),
        )
        try:
            result["balance_changes"] = balance_changes(
                meta, decoded.account_keys
            ).to_dict()
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        return result

    @_tool()
    def get_associated_token_address(
        self, mint: str, owner: str | None = None
    ) -> dict[str, Any]:
        """Derive the associated token account address of a wallet for a mint.

        Args:
            mint: The token's mint address.
            owner: Wallet address. Defaults to the agent's wallet.
        """
        balance = self.client.get_token_balance(self._address(owner), mint)
        return {
            "associated_token_address": str(balance.token_account),
            "exists": balance.exists,
            "token_program": str(balance.program_id),
        }

    @_tool()
    def validate_address(self, address: str) -> dict[str, Any]:
        """Check whether a string is a valid Solana address.

        Args:
            address: The text to check.
        """
        try:
            key = PublicKey(address)
        except (ValueError, TypeError):
            return {"valid": False, "address": address}
        return {"valid": True, "address": str(key), "on_curve": key.is_on_curve()}

    # ------------------------------------------------------------------ #
    # Tools that sign and send (only with allow_transactions=True)
    # ------------------------------------------------------------------ #

    @_tool(writes=True)
    def transfer_sol(
        self, recipient: str, amount_sol: str, memo: str | None = None
    ) -> dict[str, Any]:
        """Send SOL from the agent's wallet and wait for confirmation.

        Args:
            recipient: Destination address (base58).
            amount_sol: Amount in SOL as a decimal string, e.g. "0.05".
            memo: Optional short note recorded on chain with the transfer.
        """
        lamports = sol_to_lamport(str(amount_sol))
        if lamports <= 0:
            raise ToolError("amount_sol must be greater than zero")
        if lamports > self.max_lamports_per_transfer:
            raise ToolError(
                f"Refused: {amount_sol} SOL is above the configured limit of "
                f"{self._sol(self.max_lamports_per_transfer)} SOL per transfer"
            )
        remaining = self.max_lamports_total - self.lamports_sent
        if lamports > remaining:
            raise ToolError(
                f"Refused: {amount_sol} SOL is above what is left of this "
                f"agent's total budget ({self._sol(remaining)} SOL)"
            )
        self._address(recipient)
        self._authorize(
            "transfer_sol",
            {"recipient": recipient, "amount_sol": str(amount_sol), "memo": memo},
            f"Send {self._sol(lamports)} SOL to {recipient} on {self._cluster_name()}",
            lamports=lamports,
            fee_and_rent_lamports=_LAMPORTS_PER_SIGNATURE,
        )
        assert self.wallet is not None
        signature = self.client.transfer_sol(
            self.wallet, recipient, lamports=lamports, memo=memo
        )
        return {
            "signature": signature,
            "recipient": recipient,
            "amount_sol": str(amount_sol),
            "cluster": self._cluster_name(),
        }

    @_tool(writes=True)
    def transfer_token(
        self, recipient: str, mint: str, amount: str, memo: str | None = None
    ) -> dict[str, Any]:
        """Send an SPL token from the agent's wallet and wait for confirmation.

        Creates the recipient's token account if it does not exist.

        Args:
            recipient: The recipient's wallet address (base58).
            mint: The token's mint address.
            amount: Amount in whole tokens as a decimal string, e.g. "2.5".
            memo: Optional short note recorded on chain with the transfer.
        """
        mint_pubkey = self._address(mint)
        mint_key = str(mint_pubkey)
        recipient_pubkey = self._address(recipient)
        limit = self.token_limits.get(mint_key)
        if limit is None:
            raise ToolError(
                f"Refused: mint {mint_key} is not one of the tokens this agent "
                "is allowed to send"
            )
        try:
            value = Decimal(str(amount))
        except ArithmeticError as error:
            raise ToolError("amount must be a decimal number such as '2.5'") from error
        if not value.is_finite() or value <= 0:
            raise ToolError("amount must be greater than zero")
        if value > limit:
            raise ToolError(
                f"Refused: {amount} is above the configured limit of {limit:f} "
                f"for mint {mint_key}"
            )
        estimated_fee_and_rent = self._prepare_token_destination(
            "transfer_token", mint_pubkey, recipient_pubkey
        )
        self._authorize(
            "transfer_token",
            {"recipient": recipient, "mint": mint, "amount": str(amount), "memo": memo},
            f"Send {amount} of token {mint_key} to {recipient} on "
            f"{self._cluster_name()}",
            fee_and_rent_lamports=estimated_fee_and_rent,
        )
        assert self.wallet is not None
        signature = self.client.transfer_token(
            self.wallet, recipient, mint_key, amount=str(amount), memo=memo
        )
        return {
            "signature": signature,
            "recipient": recipient,
            "mint": mint_key,
            "amount": str(amount),
            "cluster": self._cluster_name(),
        }

    @_tool(writes=True)
    def request_airdrop(self, amount_sol: str = "1") -> dict[str, Any]:
        """Request free test SOL for the agent's wallet (devnet, testnet, local only).

        Args:
            amount_sol: Amount in SOL as a decimal string. Faucets usually cap
                requests at 1 to 5 SOL.
        """
        if self._cluster_name() == "mainnet-beta":
            raise ToolError("Airdrops do not exist on mainnet-beta")
        self._authorize(
            "request_airdrop",
            {"amount_sol": str(amount_sol)},
            f"Request a {amount_sol} SOL airdrop on {self._cluster_name()}",
        )
        assert self.wallet is not None
        signature = self.client.airdrop(self.wallet.public_key, sol=str(amount_sol))
        return {"signature": signature, "amount_sol": str(amount_sol)}

    @_tool(writes=True)
    def create_token(
        self,
        decimals: int = 6,
        name: str | None = None,
        symbol: str | None = None,
        uri: str | None = None,
    ) -> dict[str, Any]:
        """Create a new token (mint) owned by the agent's wallet.

        Giving a name and symbol creates a Token-2022 token with that metadata
        stored on chain; without them a classic SPL token is created. Costs a
        small amount of SOL for rent. Use mint_tokens afterwards to issue supply.

        Args:
            decimals: Decimal places, 0 to 9. 6 is common for currencies.
            name: Token name, e.g. "Example Coin".
            symbol: Ticker symbol, e.g. "EXM".
            uri: Optional link to a JSON metadata file.
        """
        if isinstance(decimals, bool) or not isinstance(decimals, int):
            raise ToolError("decimals must be an integer from 0 to 9, for example 6")
        if not 0 <= decimals <= 9:
            raise ToolError(
                "decimals must be from 0 to 9 (6 is common for currencies, 0 for "
                "indivisible items)"
            )
        clean_name = name or None
        clean_symbol = symbol or None
        clean_uri = uri or ""
        with_metadata = (
            clean_name is not None or clean_symbol is not None or bool(clean_uri)
        )
        if with_metadata and not (clean_name and clean_symbol):
            raise ToolError(
                "Token metadata needs both name= and symbol= (uri is optional)"
            )
        from .token import MINT_BASE_SIZE, TokenExtensionType, get_mint_len

        if with_metadata:
            assert clean_name is not None and clean_symbol is not None
            metadata_size = (
                4
                + 64
                + 4
                + 12
                + len(clean_name.encode())
                + len(clean_symbol.encode())
                + len(clean_uri.encode())
            )
            funded_space = get_mint_len(
                [TokenExtensionType.METADATA_POINTER],
                variable_len_bytes=metadata_size,
            )
        else:
            funded_space = MINT_BASE_SIZE
        estimated_fee_and_rent = 2 * _LAMPORTS_PER_SIGNATURE + _rent_exempt_minimum(
            funded_space
        )
        self._authorize(
            "create_token",
            {"decimals": decimals, "name": name, "symbol": symbol, "uri": uri},
            f"Create a token ({name or 'unnamed'}, {decimals} decimals) on "
            f"{self._cluster_name()}",
            fee_and_rent_lamports=estimated_fee_and_rent,
        )
        assert self.wallet is not None
        created = self.client.create_token(
            self.wallet,
            decimals=decimals,
            name=name or None,
            symbol=symbol or None,
            uri=uri or "",
        )
        # The agent may issue supply of a token it made itself.
        self._created_mints.add(str(created.mint))
        return {**created.to_dict(), "cluster": self._cluster_name()}

    @_tool(writes=True)
    def mint_tokens(
        self, mint: str, amount: str, recipient: str | None = None
    ) -> dict[str, Any]:
        """Issue new supply of a token whose mint authority is the agent's wallet.

        Only for tokens this agent created with create_token, and tokens its
        operator listed with a limit.

        Args:
            mint: The token's mint address.
            amount: Amount in whole tokens as a decimal string, e.g. "1000".
            recipient: Wallet to receive the tokens. Defaults to the agent's
                wallet.
        """
        assert self.wallet is not None or not self.allow_transactions
        mint_key = str(self._address(mint))
        try:
            value = Decimal(str(amount))
        except ArithmeticError as error:
            raise ToolError("amount must be a decimal number such as '1000'") from error
        if not value.is_finite() or value <= 0:
            raise ToolError("amount must be greater than zero")
        limit = self.token_limits.get(mint_key)
        if limit is None and mint_key not in self._created_mints:
            raise ToolError(
                f"Refused: this agent may only mint tokens it created itself or "
                f"that its operator listed, and mint {mint_key} is neither"
            )
        if limit is not None and value > limit:
            raise ToolError(
                f"Refused: {amount} is above the configured limit of {limit:f} "
                f"for mint {mint_key}"
            )
        # Resolved before approval, so the check and the summary are about the
        # address that will really receive the tokens.
        receiver_pubkey = self._address(recipient or None)
        receiver = str(receiver_pubkey)
        estimated_fee_and_rent = self._prepare_token_destination(
            "mint_tokens", PublicKey(mint_key), receiver_pubkey
        )
        self._authorize(
            "mint_tokens",
            {"mint": mint_key, "amount": str(amount), "recipient": receiver},
            f"Mint {amount} of token {mint_key} to {receiver} on "
            f"{self._cluster_name()}",
            fee_and_rent_lamports=estimated_fee_and_rent,
        )
        assert self.wallet is not None
        signature = self.client.mint_tokens(
            self.wallet, mint_key, receiver, amount=str(amount)
        )
        return {
            "signature": signature,
            "mint": mint_key,
            "amount": str(amount),
            "recipient": receiver,
            "cluster": self._cluster_name(),
        }
