"""Model Context Protocol server exposing Solathon's Solana tools.

Install and run::

    pip install "solathon[mcp]"
    solathon-mcp                      # read-only, mainnet-beta

It serves the tools of :class:`solathon.agent.SolanaToolkit` over stdio, so any
MCP client (Claude Code, Claude Desktop, Cursor, and others) can read balances,
tokens, accounts and transactions. Configuration is by environment variable:

``SOLANA_RPC_URL``
    RPC endpoint, or one of ``mainnet`` (default), ``devnet``, ``testnet``,
    ``localnet``.
``SOLANA_PRIVATE_KEY``
    Optional wallet: a base58 secret key, a JSON byte array, or the path of a
    Solana CLI keypair file. Without it the server is read-only.
``SOLATHON_ALLOW_TRANSACTIONS``
    Set to ``1`` to expose the tools that sign and send transactions. Needs a
    wallet. Off by default.
``SOLATHON_ALLOW_MAINNET``
    Set to ``1`` to let those tools run on mainnet-beta. Off by default.
``SOLATHON_MAX_SOL_PER_TRANSFER`` / ``SOLATHON_MAX_SOL_TOTAL``
    SOL limits per transfer (default ``0.1``) and in total (default ``1``).
``SOLATHON_MAX_FEE_AND_RENT_SOL``
    Optional SOL cap for transaction fees and account-creation rent. Defaults
    to ``SOLATHON_MAX_SOL_TOTAL`` when unset.
``SOLATHON_TOKEN_LIMITS``
    Tokens the wallet may send, as ``mint=limit`` pairs separated by commas,
    for example ``EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v=25``.
``SOLATHON_ALLOWED_RECIPIENTS``
    Optional comma-separated addresses transfers may go to.
``SOLATHON_MAX_TRANSACTIONS``
    How many transactions one server process may send (default ``25``).

Example client configuration (Claude Code: ``claude mcp add solana -- solathon-mcp``)::

    {"mcpServers": {"solana": {"command": "solathon-mcp",
                               "env": {"SOLANA_RPC_URL": "devnet"}}}}
"""

from __future__ import annotations

import argparse
import copy
import inspect
import json
import os
import sys
from collections.abc import Callable, Mapping
from typing import Annotated, Any

from . import __version__
from .agent import SolanaToolkit, ToolError, ToolSpec
from .client import Client
from .keypair import Keypair

__all__ = ["build_server", "main", "toolkit_from_env"]

CLUSTER_URLS = {
    "mainnet": "https://api.mainnet-beta.solana.com",
    "mainnet-beta": "https://api.mainnet-beta.solana.com",
    "devnet": "https://api.devnet.solana.com",
    "testnet": "https://api.testnet.solana.com",
    "localnet": "http://127.0.0.1:8899",
    "localhost": "http://127.0.0.1:8899",
}

INSTRUCTIONS = (
    "Tools for the Solana blockchain. Amounts are decimal strings in whole "
    "units (SOL or tokens) unless a field name says lamports or base units. "
    "Addresses and signatures are base58 strings. Call get_wallet_address "
    "first to learn which wallet and cluster this server uses and whether it "
    "may send transactions. If a transfer reports an unknown outcome, look "
    "the signature up with get_transaction before sending again."
)


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _list(env: Mapping[str, str], name: str) -> list[str]:
    return [item.strip() for item in env.get(name, "").split(",") if item.strip()]


def toolkit_from_env(env: Mapping[str, str] | None = None) -> SolanaToolkit:
    """Build the toolkit the server exposes from environment variables.

    Raises:
        ValueError: A setting is malformed, or transactions were enabled
            without a wallet. The message never contains the private key.
    """
    env = os.environ if env is None else env
    url = env.get("SOLANA_RPC_URL", "").strip() or "mainnet"
    url = CLUSTER_URLS.get(url.lower(), url)
    if not url.startswith(("http://", "https://")):
        raise ValueError(
            "SOLANA_RPC_URL must be an http(s) URL or one of: "
            + ", ".join(sorted(CLUSTER_URLS))
        )
    wallet = None
    secret = env.get("SOLANA_PRIVATE_KEY", "").strip()
    if secret:
        wallet = Keypair._from_env_value(secret)
        if wallet is None:
            raise ValueError(
                "SOLANA_PRIVATE_KEY is not a base58 secret key, a JSON byte "
                "array, or the path of a readable keypair file"
            )
    allow_transactions = _flag(env, "SOLATHON_ALLOW_TRANSACTIONS")
    if allow_transactions and wallet is None:
        raise ValueError(
            "SOLATHON_ALLOW_TRANSACTIONS is set but SOLANA_PRIVATE_KEY is not: "
            "sending transactions needs a wallet"
        )
    token_limits: dict[str, str] = {}
    for pair in _list(env, "SOLATHON_TOKEN_LIMITS"):
        mint, separator, limit = pair.partition("=")
        if not separator or not mint.strip() or not limit.strip():
            raise ValueError(
                "SOLATHON_TOKEN_LIMITS must look like 'mint=limit,mint=limit'"
            )
        token_limits[mint.strip()] = limit.strip()
    try:
        max_transactions = int(env.get("SOLATHON_MAX_TRANSACTIONS", "25"))
    except ValueError:
        raise ValueError("SOLATHON_MAX_TRANSACTIONS must be an integer") from None
    recipients = _list(env, "SOLATHON_ALLOWED_RECIPIENTS")
    if "SOLATHON_ALLOWED_RECIPIENTS" in env and not recipients:
        # An empty list must not quietly turn into "anyone".
        raise ValueError(
            "SOLATHON_ALLOWED_RECIPIENTS is set but lists no addresses. Give "
            "it at least one address, or remove the variable to allow any "
            "recipient."
        )
    max_fee_and_rent_sol = env.get("SOLATHON_MAX_FEE_AND_RENT_SOL")
    try:
        return SolanaToolkit(
            Client(url),
            wallet,
            allow_transactions=allow_transactions,
            allow_mainnet=_flag(env, "SOLATHON_ALLOW_MAINNET"),
            max_sol_per_transfer=env.get("SOLATHON_MAX_SOL_PER_TRANSFER", "0.1"),
            max_sol_total=env.get("SOLATHON_MAX_SOL_TOTAL", "1"),
            max_fee_and_rent_sol=max_fee_and_rent_sol,
            token_limits=token_limits,
            max_transactions=max_transactions,
            allowed_recipients=recipients or None,
        )
    except TypeError as error:
        raise ValueError(str(error)) from error


def _mcp() -> tuple[Any, type[Exception]]:
    """The installed ``mcp`` package's server class and tool-error type."""
    try:  # mcp 2.x
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

        return MCPServer, MCPToolError
    except ImportError:
        pass
    try:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError as MCPToolError

        return FastMCP, MCPToolError
    except ImportError:
        raise ImportError(
            "The MCP server needs the 'mcp' package: pip install \"solathon[mcp]\""
        ) from None


_PYTHON_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool}


def _wrap(
    toolkit: SolanaToolkit, spec: ToolSpec, error_type: type[Exception]
) -> Callable[..., Any]:
    """A function MCP can introspect: typed, described, routed through ``call``."""
    from pydantic import Field

    required = set(spec.input_schema.get("required", ()))
    properties = spec.input_schema["properties"]

    def tool(**arguments: Any) -> dict[str, Any]:
        present = {
            key: value
            for key, value in arguments.items()
            if value is not None
            or key in required
            or key not in properties
            or "default" in properties[key]
        }
        try:
            return toolkit.call(spec.name, present)
        except ToolError as error:
            # Reported to the model as a tool error carrying this message.
            raise error_type(str(error)) from None

    parameters = []
    for name, schema in properties.items():
        python_type: Any = _PYTHON_TYPES[schema["type"]]
        if name in required:
            default: Any = inspect.Parameter.empty
        elif "default" in schema:
            # The schema an MCP client sees states the tool's real default.
            default = schema["default"]
        else:
            python_type = python_type | None
            default = None
        parameters.append(
            inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                default=default,
                annotation=Annotated[
                    python_type, Field(description=schema["description"])
                ],
            )
        )
    tool.__name__ = spec.name
    tool.__doc__ = spec.description
    tool.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        parameters, return_annotation=dict[str, Any]
    )
    tool.__annotations__ = {
        **{parameter.name: parameter.annotation for parameter in parameters},
        "return": dict[str, Any],
    }
    return tool


def build_server(toolkit: SolanaToolkit | None = None) -> Any:
    """Create the MCP server (not yet running) for a toolkit.

    Args:
        toolkit: The tools to serve. Defaults to :func:`toolkit_from_env`.

    Returns:
        An ``mcp`` server object; call ``.run()`` to serve over stdio.
    """
    server_class, error_type = _mcp()
    toolkit = toolkit_from_env() if toolkit is None else toolkit
    accepted = inspect.signature(server_class.__init__).parameters
    options: dict[str, Any] = {"instructions": INSTRUCTIONS}
    if "version" in accepted:
        options["version"] = __version__
    if "log_level" in accepted:
        options["log_level"] = "WARNING"
    server = server_class("solathon", **options)
    from pydantic import ConfigDict

    with_hints = "annotations" in inspect.signature(server.add_tool).parameters
    for spec in toolkit.tools:
        extra: dict[str, Any] = {}
        if with_hints:
            from mcp.types import ToolAnnotations

            extra["annotations"] = ToolAnnotations(
                readOnlyHint=not spec.writes,
                destructiveHint=spec.writes,
                idempotentHint=not spec.writes,
                openWorldHint=True,
            )
        server.add_tool(
            _wrap(toolkit, spec, error_type),
            name=spec.name,
            description=spec.description,
            **extra,
        )
        tool = server._tool_manager._tools[spec.name]
        arg_model = tool.fn_metadata.arg_model
        arg_model.model_config = ConfigDict(
            **{**arg_model.model_config, "extra": "forbid", "strict": True}
        )
        arg_model.model_rebuild(force=True)
        tool.parameters = copy.deepcopy(spec.input_schema)
    return server


def main(argv: list[str] | None = None) -> int:
    """Entry point of the ``solathon-mcp`` command."""
    parser = argparse.ArgumentParser(
        prog="solathon-mcp",
        description="MCP server with Solana tools (stdio transport). "
        "Configured by environment variables; see --help-env.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="print the tools this configuration exposes as JSON, then exit",
    )
    parser.add_argument(
        "--help-env",
        action="store_true",
        help="describe the environment variables, then exit",
    )
    options = parser.parse_args(argv)
    if options.help_env:
        print(__doc__)
        return 0
    try:
        toolkit = toolkit_from_env()
    except ValueError as error:
        print(f"solathon-mcp: {error}", file=sys.stderr)
        return 2
    if options.list_tools:
        print(json.dumps(toolkit.anthropic_tools(), indent=2))
        return 0
    try:
        server = build_server(toolkit)
    except ImportError as error:
        print(f"solathon-mcp: {error}", file=sys.stderr)
        return 2
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
