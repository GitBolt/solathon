"""Agent toolkit and MCP server: schemas, guard rails and tool results.

Tools are run against a scripted JSON-RPC endpoint (``httpx.MockTransport``).
The same tools are exercised against a real validator in the live suite.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from solathon import Client, Keypair, PublicKey, TransactionOutcomeUnknownError
from solathon.agent import (
    DEVNET_GENESIS_HASH,
    MAINNET_GENESIS_HASH,
    SolanaToolkit,
    ToolCall,
    ToolError,
)
from solathon.token import TOKEN_PROGRAM_ID, get_associated_token_address
from solathon.transaction import Transaction

WALLET = Keypair.from_seed(bytes(range(32)))
RECIPIENT = "B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai"
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
BLOCKHASH = "4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi"


def _account(owner: PublicKey, data: bytes) -> dict[str, Any]:
    return {
        "owner": str(owner),
        "lamports": 2_039_280,
        "executable": False,
        "data": [base64.b64encode(data).decode(), "base64"],
    }


def _mint(decimals: int = 6) -> dict[str, Any]:
    data = bytes(36) + (10**12).to_bytes(8, "little") + bytes([decimals, 1]) + bytes(36)
    return _account(TOKEN_PROGRAM_ID, data)


def _token_account(owner: PublicKey, amount: int) -> dict[str, Any]:
    data = (
        bytes(PublicKey(MINT))
        + bytes(owner)
        + amount.to_bytes(8, "little")
        + bytes(36)
        + b"\x01"
        + bytes(56)
    )
    return _account(TOKEN_PROGRAM_ID, data)


class Node:
    """A scripted RPC node that records every request."""

    def __init__(self, genesis: str = DEVNET_GENESIS_HASH) -> None:
        self.genesis = genesis
        self.calls: list[tuple[str, Any]] = []
        self.sent: list[bytes] = []
        source = get_associated_token_address(WALLET.public_key, MINT)
        self.accounts: dict[str, Any] = {
            MINT: _mint(),
            str(source): _token_account(WALLET.public_key, 50_000_000),
        }

    def __call__(self, method: str, params: Any) -> Any:
        self.calls.append((method, params))
        if method == "getGenesisHash":
            return self.genesis
        if method == "getBalance":
            return {"context": {"slot": 1}, "value": 1_500_000_000}
        if method == "getLatestBlockhash":
            return {
                "context": {"slot": 1},
                "value": {"blockhash": BLOCKHASH, "lastValidBlockHeight": 150},
            }
        if method == "simulateTransaction":
            return {
                "context": {"slot": 1},
                "value": {"err": None, "logs": [], "unitsConsumed": 450},
            }
        if method == "sendTransaction":
            self.sent.append(base64.b64decode(params[0]))
            return "ignored"
        if method == "getSignatureStatuses":
            return {
                "context": {"slot": 1},
                "value": [{"err": None, "confirmationStatus": "confirmed"}],
            }
        if method == "getMultipleAccounts":
            return {
                "context": {"slot": 1},
                "value": [self.accounts.get(address) for address in params[0]],
            }
        if method == "getAccountInfo":
            return {"context": {"slot": 1}, "value": self.accounts.get(params[0])}
        if method == "getMinimumBalanceForRentExemption":
            return (params[0] + 128) * 6960
        if method == "requestAirdrop":
            return "5" * 88
        raise AssertionError(f"unexpected RPC method {method}")

    def client(self) -> Client:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            result = self(body["method"], body.get("params", []))
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
            )

        return Client(
            "http://rpc.test",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]


def spending(node: Node, **options: Any) -> SolanaToolkit:
    return SolanaToolkit(node.client(), WALLET, allow_transactions=True, **options)


# --------------------------------------------------------------------------- #
# Tool definitions
# --------------------------------------------------------------------------- #


def test_read_only_by_default() -> None:
    toolkit = SolanaToolkit(Node().client(), WALLET)
    assert toolkit.tools and not any(tool.writes for tool in toolkit.tools)
    names = {tool.name for tool in toolkit.tools}
    assert "get_sol_balance" in names and "transfer_sol" not in names
    with pytest.raises(ToolError, match="Unknown tool 'transfer_sol'"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})


def test_spending_tools_need_a_wallet() -> None:
    with pytest.raises(ValueError, match="needs a wallet"):
        SolanaToolkit(Node().client(), allow_transactions=True)


def test_every_tool_has_a_description_and_a_complete_schema() -> None:
    toolkit = spending(Node())
    assert len(toolkit.tools) >= 16
    for tool in toolkit.tools:
        assert len(tool.description) > 20, tool.name
        schema = tool.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        for name, parameter in schema["properties"].items():
            assert parameter["type"] in {"string", "integer", "number", "boolean"}
            assert parameter["description"], f"{tool.name}.{name} has no description"
        assert set(schema.get("required", ())) <= set(schema["properties"])
    json.dumps(toolkit.anthropic_tools())
    json.dumps(toolkit.openai_tools())


def test_definitions_match_the_model_api_formats() -> None:
    toolkit = SolanaToolkit(Node().client())
    anthropic = toolkit.anthropic_tools()[0]
    assert set(anthropic) == {"name", "description", "input_schema"}
    openai = toolkit.openai_tools()[0]
    assert openai["type"] == "function"
    assert set(openai["function"]) == {"name", "description", "parameters"}
    schema = next(
        tool.input_schema for tool in toolkit.tools if tool.name == "get_token_balance"
    )
    assert schema["required"] == ["mint"]
    assert set(schema["properties"]) == {"mint", "address"}


def test_run_always_returns_json_and_reports_errors_as_data() -> None:
    toolkit = SolanaToolkit(Node().client())
    assert json.loads(toolkit.run("validate_address", {"address": "nope"})) == {
        "valid": False,
        "address": "nope",
    }
    assert "error" in json.loads(toolkit.run("no_such_tool"))
    bad = json.loads(toolkit.run("get_sol_balance", {"adress": RECIPIENT}))
    assert "unknown ['adress']" in bad["error"]
    assert "address is required" in json.loads(toolkit.run("get_sol_balance"))["error"]


# --------------------------------------------------------------------------- #
# Read tools
# --------------------------------------------------------------------------- #


def test_balances_come_back_as_exact_strings() -> None:
    node = Node()
    toolkit = SolanaToolkit(node.client(), WALLET)
    assert toolkit.call("get_sol_balance") == {
        "address": str(WALLET.public_key),
        "sol": "1.500000000",
        "lamports": 1_500_000_000,
    }
    balance = toolkit.call("get_token_balance", {"mint": MINT})
    assert balance["amount"] == "50000000" and balance["ui_amount"] == "50.000000"
    assert toolkit.call("get_wallet_address")["cluster"] == "devnet"


def test_account_info_names_what_an_account_is() -> None:
    node = Node()
    toolkit = SolanaToolkit(node.client())
    assert toolkit.call("get_account_info", {"address": MINT})["kind"] == "token_mint"
    source = str(get_associated_token_address(WALLET.public_key, MINT))
    assert toolkit.call("get_account_info", {"address": source})["kind"] == (
        "token_account"
    )
    assert toolkit.call("get_account_info", {"address": RECIPIENT}) == {
        "address": RECIPIENT,
        "exists": False,
    }


# --------------------------------------------------------------------------- #
# Guard rails
# --------------------------------------------------------------------------- #


def test_transfer_sol_signs_what_was_asked_and_nothing_else() -> None:
    node = Node()
    toolkit = spending(node)
    result = toolkit.call(
        "transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.05", "memo": "rent"}
    )
    assert result["cluster"] == "devnet" and result["amount_sol"] == "0.05"
    transaction = Transaction.from_buffer(node.sent[0])
    transfer = next(
        ix
        for ix in transaction.instructions
        if str(ix.program_id) == "11111111111111111111111111111111"
    )
    assert bytes(transfer.data)[4:] == (50_000_000).to_bytes(8, "little")
    assert str(transfer.keys[1].public_key) == RECIPIENT


@pytest.mark.parametrize(
    ("options", "arguments", "message"),
    [
        ({}, {"amount_sol": "0.2"}, "above the configured limit of 0.1 SOL"),
        ({"max_sol_total": "0.03"}, {"amount_sol": "0.05"}, "total budget"),
        ({}, {"amount_sol": "0"}, "greater than zero"),
        ({}, {"amount_sol": "-1"}, "unsigned|greater than zero"),
        ({"allowed_recipients": [MINT]}, {"amount_sol": "0.01"}, "allowed list"),
        ({"max_transactions": 0}, {"amount_sol": "0.01"}, "all 0 transactions"),
        ({"approve": lambda call: False}, {"amount_sol": "0.01"}, "Not approved"),
    ],
)
def test_refusals_happen_before_any_transaction_request(
    options: dict[str, Any], arguments: dict[str, Any], message: str
) -> None:
    node = Node()
    toolkit = spending(node, **options)
    with pytest.raises(ToolError, match=message):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, **arguments})
    assert node.sent == []
    assert "getLatestBlockhash" not in node.methods


def test_mainnet_is_off_until_explicitly_allowed() -> None:
    node = Node(genesis=MAINNET_GENESIS_HASH)
    toolkit = spending(node)
    arguments = {"recipient": RECIPIENT, "amount_sol": "0.01"}
    with pytest.raises(ToolError, match="mainnet-beta are disabled"):
        toolkit.call("transfer_sol", arguments)
    assert node.sent == []
    with pytest.raises(ToolError, match="do not exist on mainnet"):
        toolkit.call("request_airdrop", {})

    node = Node(genesis=MAINNET_GENESIS_HASH)
    allowed = spending(node, allow_mainnet=True)
    assert allowed.call("transfer_sol", arguments)["cluster"] == "mainnet-beta"
    assert len(node.sent) == 1


def test_the_total_budget_counts_every_attempt() -> None:
    node = Node()
    toolkit = spending(node, max_sol_total="0.15")
    arguments = {"recipient": RECIPIENT, "amount_sol": "0.1"}
    toolkit.call("transfer_sol", arguments)
    with pytest.raises(ToolError, match=r"total budget \(0\.05 SOL\)"):
        toolkit.call("transfer_sol", arguments)
    assert len(node.sent) == 1


def test_a_transfer_with_an_unknown_outcome_still_uses_budget() -> None:
    # A send that could not be confirmed may still land, so it has to count.
    node = Node()
    toolkit = spending(node, max_sol_total="0.1")

    def unconfirmed(*args: Any, **kwargs: Any) -> str:
        raise TransactionOutcomeUnknownError("sig", "was not confirmed in time")

    toolkit.client.transfer_sol = unconfirmed  # type: ignore[method-assign]
    arguments = {"recipient": RECIPIENT, "amount_sol": "0.1"}
    with pytest.raises(ToolError, match="before sending again"):
        toolkit.call("transfer_sol", arguments)
    with pytest.raises(ToolError, match="total budget"):
        toolkit.call("transfer_sol", arguments)


def test_tokens_can_only_be_sent_when_their_mint_is_listed() -> None:
    node = Node()
    arguments = {"recipient": RECIPIENT, "mint": MINT, "amount": "5"}
    with pytest.raises(ToolError, match="not one of the tokens"):
        spending(node).call("transfer_token", arguments)
    assert node.sent == []

    toolkit = spending(node, token_limits={MINT: "10"})
    with pytest.raises(ToolError, match="above the configured limit of 10"):
        toolkit.call("transfer_token", {**arguments, "amount": "10.000001"})
    assert node.sent == []
    assert toolkit.call("transfer_token", arguments)["amount"] == "5"
    transfer = Transaction.from_buffer(node.sent[0]).instructions[-1]
    assert bytes(transfer.data) == b"\x0c" + (5_000_000).to_bytes(8, "little") + b"\x06"


def test_the_approval_callback_sees_a_plain_summary() -> None:
    node = Node()
    seen: list[ToolCall] = []
    toolkit = spending(node, approve=lambda call: seen.append(call) or True)
    toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})
    assert seen[0].name == "transfer_sol"
    assert seen[0].summary == f"Send 0.01 SOL to {RECIPIENT} on devnet"
    assert seen[0].arguments["amount_sol"] == "0.01"


# --------------------------------------------------------------------------- #
# MCP server
# --------------------------------------------------------------------------- #


def test_environment_configuration_is_read_only_without_a_key() -> None:
    from solathon.mcp_server import toolkit_from_env

    toolkit = toolkit_from_env({"SOLANA_RPC_URL": "devnet"})
    assert toolkit.wallet is None and not toolkit.allow_transactions
    assert toolkit.client.endpoint == "https://api.devnet.solana.com"
    assert toolkit_from_env({}).client.endpoint == (
        "https://api.mainnet-beta.solana.com"
    )


def test_environment_configuration_enables_spending_only_when_asked() -> None:
    from solathon.mcp_server import toolkit_from_env

    secret = WALLET.to_base58_string()
    env = {"SOLANA_RPC_URL": "http://127.0.0.1:8899", "SOLANA_PRIVATE_KEY": secret}
    assert not toolkit_from_env(env).allow_transactions
    toolkit = toolkit_from_env(
        {
            **env,
            "SOLATHON_ALLOW_TRANSACTIONS": "1",
            "SOLATHON_MAX_SOL_PER_TRANSFER": "0.5",
            "SOLATHON_TOKEN_LIMITS": f"{MINT}=25",
            "SOLATHON_ALLOWED_RECIPIENTS": f"{RECIPIENT}, {MINT}",
            "SOLATHON_MAX_TRANSACTIONS": "3",
        }
    )
    assert toolkit.allow_transactions and not toolkit.allow_mainnet
    assert toolkit.wallet is not None
    assert toolkit.wallet.public_key == WALLET.public_key
    assert toolkit.max_lamports_per_transfer == 500_000_000
    assert str(toolkit.token_limits[MINT]) == "25"
    assert toolkit.allowed_recipients == {RECIPIENT, MINT}
    assert toolkit.max_transactions == 3


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"SOLATHON_ALLOW_TRANSACTIONS": "1"}, "needs a wallet"),
        ({"SOLANA_RPC_URL": "ftp://x"}, "http"),
        ({"SOLATHON_TOKEN_LIMITS": "abc"}, "mint=limit"),
        ({"SOLATHON_MAX_TRANSACTIONS": "many"}, "integer"),
        ({"SOLANA_PRIVATE_KEY": "hunter2/secret"}, "SOLANA_PRIVATE_KEY is not"),
    ],
)
def test_bad_configuration_is_explained_without_echoing_secrets(
    env: dict[str, str], message: str
) -> None:
    from solathon.mcp_server import toolkit_from_env

    with pytest.raises(ValueError, match=message) as error:
        toolkit_from_env(env)
    assert "hunter2" not in str(error.value)


def test_mcp_server_serves_the_toolkit() -> None:
    pytest.importorskip("mcp")
    from solathon.mcp_server import build_server

    node = Node()
    server = build_server(spending(node))
    tools = asyncio.run(server.list_tools())
    by_name = {tool.name: tool for tool in tools}
    assert {"get_sol_balance", "transfer_sol", "create_token"} <= set(by_name)
    schema = (
        getattr(by_name["transfer_sol"], "input_schema", None)
        or by_name["transfer_sol"].inputSchema
    )
    assert set(schema["required"]) == {"recipient", "amount_sol"}
    assert schema["properties"]["amount_sol"]["description"].startswith("Amount in SOL")


def test_transport_failures_become_tool_errors_without_the_rpc_url() -> None:
    import httpx

    secret_url = "https://rpc.example.com/?api-key=SECRET-KEY-123"

    def handler(request: httpx.Request) -> httpx.Response:
        if b"getBalance" in request.content:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(401, text="unauthorized", request=request)

    client = Client(
        secret_url,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=0,
    )
    toolkit = SolanaToolkit(client)
    status = json.loads(toolkit.run("get_network_status"))["error"]
    balance = json.loads(toolkit.run("get_sol_balance", {"address": "1" * 32}))["error"]
    assert "HTTP 401" in status and "Could not reach" in balance
    assert "SECRET" not in status + balance and "rpc.example" not in status + balance


# --------------------------------------------------------------------------- #
# Second review round: guard rails
# --------------------------------------------------------------------------- #


def _owned_mint() -> dict[str, Any]:
    """A mint whose mint authority is the agent's wallet."""
    data = (
        b"\x01\x00\x00\x00"
        + bytes(WALLET.public_key)
        + (10**12).to_bytes(8, "little")
        + bytes([6, 1])
        + bytes(36)
    )
    return _account(TOKEN_PROGRAM_ID, data)


def test_concurrent_calls_cannot_share_the_same_remaining_budget() -> None:
    import threading
    import time

    node = Node()

    def slow_approval(_call: ToolCall) -> bool:
        time.sleep(0.05)  # A person deciding: the widest window for a race.
        return True

    toolkit = spending(
        node, max_sol_total="0.1", max_transactions=1, approve=slow_approval
    )
    results: list[str] = []

    def spend() -> None:
        results.append(
            toolkit.run("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.1"})
        )

    threads = [threading.Thread(target=spend) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum("signature" in result for result in results) == 1
    assert toolkit.lamports_sent == 100_000_000 and toolkit.transactions_sent == 1
    assert len(node.sent) == 1


def test_minting_needs_a_listed_mint_or_one_the_agent_created() -> None:
    node = Node()
    node.accounts[MINT] = _owned_mint()
    node.accounts[str(WALLET.public_key)] = _account(PublicKey("1" * 32), b"")
    seen: list[ToolCall] = []

    # Nothing listed: the wallet's authority over an existing token is not
    # enough for the agent to issue supply.
    toolkit = spending(node)
    with pytest.raises(ToolError, match="may only mint tokens it created"):
        toolkit.call("mint_tokens", {"mint": MINT, "amount": "99999"})
    assert node.sent == [] and "getGenesisHash" not in node.methods

    toolkit = spending(
        node,
        token_limits={MINT: "100"},
        allowed_recipients=[],
        approve=lambda call: seen.append(call) or True,
    )
    with pytest.raises(ToolError, match="above the configured limit of 100"):
        toolkit.call("mint_tokens", {"mint": MINT, "amount": "100.000001"})
    with pytest.raises(ToolError, match="not on the allowed list"):
        toolkit.call(
            "mint_tokens", {"mint": MINT, "amount": "5", "recipient": RECIPIENT}
        )
    assert node.sent == []

    # The default recipient is resolved before approval and shown to the approver.
    minted = toolkit.call("mint_tokens", {"mint": MINT, "amount": "5"})
    assert minted["recipient"] == str(WALLET.public_key)
    assert seen[-1].arguments["recipient"] == str(WALLET.public_key)
    assert str(WALLET.public_key) in seen[-1].summary
    assert len(node.sent) == 1

    # A token made by this toolkit may be minted without being listed.
    toolkit = spending(node)
    toolkit._created_mints.add(MINT)
    assert toolkit.call("mint_tokens", {"mint": MINT, "amount": "99999"})["signature"]


@pytest.mark.parametrize("answer", ["no", 1, object(), None, False])
def test_only_true_is_an_approval(answer: Any) -> None:
    node = Node()
    toolkit = spending(node, approve=lambda _call: answer)
    with pytest.raises(ToolError, match="Not approved"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})
    assert node.sent == [] and toolkit.transactions_sent == 0


def test_a_failing_or_async_approval_refuses_without_leaking_details() -> None:
    node = Node()

    def broken(_call: ToolCall) -> bool:
        raise ValueError("internal ticket SECRET-42")

    async def later(_call: ToolCall) -> bool:
        return True

    arguments = {"recipient": RECIPIENT, "amount_sol": "0.01"}
    failed = json.loads(spending(node, approve=broken).run("transfer_sol", arguments))
    assert "Not approved" in failed["error"] and "SECRET" not in failed["error"]
    unawaited = json.loads(spending(node, approve=later).run("transfer_sol", arguments))
    assert "asynchronous" in unawaited["error"]
    assert node.sent == []


def test_the_cluster_is_checked_again_before_every_transaction() -> None:
    node = Node()
    toolkit = spending(node)
    assert toolkit.call("get_wallet_address")["cluster"] == "devnet"
    # The same client now reaches mainnet (a proxy was re-pointed).
    node.genesis = MAINNET_GENESIS_HASH
    with pytest.raises(ToolError, match="mainnet-beta are disabled"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})
    assert node.sent == []

    node.genesis = None  # type: ignore[assignment]
    with pytest.raises(ToolError, match="did not say which cluster"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})
    assert node.sent == []


@pytest.mark.parametrize("limit", ["Infinity", "NaN", "-1", "lots"])
def test_token_limits_must_be_finite_amounts(limit: str) -> None:
    with pytest.raises(ValueError, match="token_limits"):
        spending(Node(), token_limits={MINT: limit})


def test_missing_execution_results_are_reported_as_unknown() -> None:
    class Partial(Node):
        def __call__(self, method: str, params: Any) -> Any:
            if method == "getSignaturesForAddress":
                return [
                    {"signature": "a", "slot": 1, "err": None},
                    {"signature": "b", "slot": 2, "err": {"InstructionError": [0, 1]}},
                    {"signature": "c", "slot": 3},
                ]
            return super().__call__(method, params)

    toolkit = SolanaToolkit(Partial().client(), WALLET)
    listed = toolkit.call("get_recent_transactions")["transactions"]
    assert [entry["succeeded"] for entry in listed] == [True, False, None]


def test_unexpected_failures_never_carry_their_own_text() -> None:
    class Broken(Node):
        def __call__(self, method: str, params: Any) -> Any:
            if method == "getEpochInfo":
                raise RuntimeError("https://rpc.example.com/?api-key=SECRET")
            return super().__call__(method, params)

    toolkit = SolanaToolkit(Broken().client(), WALLET)
    error = json.loads(toolkit.run("get_network_status"))["error"]
    assert "RuntimeError" in error and "SECRET" not in error


def test_reported_amounts_ignore_the_decimal_context() -> None:
    from decimal import localcontext

    node = Node()
    toolkit = spending(node, max_sol_per_transfer="0.123456789")
    with localcontext() as context:
        context.prec = 2
        balance = toolkit.call("get_sol_balance")
        with pytest.raises(ToolError, match="limit of 0.123456789 SOL"):
            toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.2"})
    assert balance == {
        "address": str(WALLET.public_key),
        "sol": "1.500000000",
        "lamports": 1_500_000_000,
    }


@pytest.mark.parametrize("value", ["", "  ", ",", " , "])
def test_an_empty_recipient_list_is_an_error_not_an_open_door(value: str) -> None:
    from solathon.mcp_server import toolkit_from_env

    with pytest.raises(ValueError, match="lists no addresses"):
        toolkit_from_env(
            {"SOLANA_RPC_URL": "devnet", "SOLATHON_ALLOWED_RECIPIENTS": value}
        )
    with pytest.raises(ValueError, match="token_limits"):
        toolkit_from_env(
            {"SOLANA_RPC_URL": "devnet", "SOLATHON_TOKEN_LIMITS": f"{MINT}=Infinity"}
        )


def test_tool_schemas_state_real_defaults() -> None:
    toolkit = spending(Node())
    schemas = {tool.name: tool.input_schema for tool in toolkit.tools}
    assert schemas["create_token"]["properties"]["decimals"]["default"] == 6
    assert schemas["request_airdrop"]["properties"]["amount_sol"]["default"] == "1"
    assert "default" not in schemas["transfer_sol"]["properties"]["memo"]


def test_mcp_schema_matches_the_toolkit_defaults() -> None:
    pytest.importorskip("mcp")
    import asyncio

    from solathon.mcp_server import build_server

    server = build_server(spending(Node()))
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    schema = (
        getattr(tools["create_token"], "input_schema", None)
        or tools["create_token"].inputSchema
    )
    decimals = schema["properties"]["decimals"]
    assert decimals["default"] == 6 and decimals.get("type") == "integer"


# --------------------------------------------------------------------------- #
# R3.1: Fee and rent budget accounting
# --------------------------------------------------------------------------- #


def _token_2022_mint_with_transfer_fee() -> dict[str, Any]:
    from solathon.token import TOKEN_2022_PROGRAM_ID, TokenExtensionType

    base = (
        b"\x01\x00\x00\x00"
        + bytes(WALLET.public_key)
        + (10**12).to_bytes(8, "little")
        + bytes([6, 1])
        + bytes(36)
    )
    tlv = (
        int(TokenExtensionType.TRANSFER_FEE_CONFIG).to_bytes(2, "little")
        + (108).to_bytes(2, "little")
        + bytes(108)
    )
    data = base + bytes(165 - len(base)) + b"\x01" + tlv
    return _account(TOKEN_2022_PROGRAM_ID, data)


def _token_2022_account(
    owner: PublicKey,
    amount: int = 0,
    *,
    mint: str = MINT,
    immutable_owner: bool = True,
) -> dict[str, Any]:
    from solathon.token import TOKEN_2022_PROGRAM_ID, TokenExtensionType

    base = (
        bytes(PublicKey(mint))
        + bytes(owner)
        + amount.to_bytes(8, "little")
        + bytes(36)
        + b"\x01"
        + bytes(56)
    )
    if not immutable_owner:
        return _account(TOKEN_2022_PROGRAM_ID, base)
    tlv = int(TokenExtensionType.IMMUTABLE_OWNER).to_bytes(2, "little") + (0).to_bytes(
        2, "little"
    )
    return _account(TOKEN_2022_PROGRAM_ID, base + b"\x02" + tlv)


def test_zero_total_budget_blocks_fee_and_rent_spending_operations() -> None:
    node = Node()
    node.accounts[MINT] = _owned_mint()
    node.accounts[str(WALLET.public_key)] = _account(PublicKey("1" * 32), b"")
    toolkit = spending(node, max_sol_total="0", token_limits={MINT: "10"})

    with pytest.raises(ToolError, match="total budget"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})
    with pytest.raises(ToolError, match="fee and rent budget"):
        toolkit.call("create_token", {})
    with pytest.raises(ToolError, match="fee and rent budget"):
        toolkit.call("mint_tokens", {"mint": MINT, "amount": "1"})
    with pytest.raises(ToolError, match="fee and rent budget"):
        toolkit.call(
            "transfer_token", {"recipient": RECIPIENT, "mint": MINT, "amount": "1"}
        )
    assert node.sent == []
    assert toolkit.fee_and_rent_lamports_spent == 0
    assert toolkit.lamports_sent == 0


def test_explicit_fee_and_rent_budget_allows_token_ops_but_blocks_sol_transfer() -> (
    None
):
    node = Node()
    toolkit = spending(
        node,
        max_sol_total="0",
        max_fee_and_rent_sol="0.005",
        token_limits={MINT: "10"},
    )
    assert toolkit.max_fee_and_rent_lamports == 5_000_000
    assert toolkit.max_lamports_total == 0

    with pytest.raises(ToolError, match="total budget"):
        toolkit.call("transfer_sol", {"recipient": RECIPIENT, "amount_sol": "0.01"})

    # 1st create_token: 2 * 5_000 + (82 + 128) * 6960 = 1_471_600 lamports
    toolkit.call("create_token", {})
    assert toolkit.lamports_sent == 0
    assert toolkit.fee_and_rent_lamports_spent == 1_471_600

    # 2nd create_token (metadata): 2 * 5_000 + (234+4+64+4+12+7+3 + 128) * 6960
    # = 10_000 + (328 + 128) * 6960 = 3_183_760 lamports; total = 4_655_360 <= 5_000_000
    toolkit.call("create_token", {"name": "Example", "symbol": "EXM"})
    assert toolkit.lamports_sent == 0
    assert toolkit.fee_and_rent_lamports_spent == 4_655_360

    # 3rd create_token exceeds remaining 344_640 lamports
    with pytest.raises(ToolError, match="fee and rent budget"):
        toolkit.call("create_token", {})
    assert len(node.sent) == 2


def test_token_2022_ata_space_is_used_for_rent_accounting() -> None:
    from solathon.token import TOKEN_2022_PROGRAM_ID, get_associated_token_address

    node = Node()
    mint_2022 = str(Keypair.from_seed(bytes(range(1, 33))).public_key)
    node.accounts[mint_2022] = _token_2022_mint_with_transfer_fee()
    src_2022 = get_associated_token_address(
        WALLET.public_key, mint_2022, TOKEN_2022_PROGRAM_ID
    )
    node.accounts[str(src_2022)] = _token_2022_account(
        WALLET.public_key, 50_000_000, mint=mint_2022
    )

    # Expected ATA len: IMMUTABLE_OWNER (0) + TRANSFER_FEE_AMOUNT (8)
    # = 166 + 4 + 0 + 4 + 8 = 182; rent = (182 + 128) * 6960 = 2_157_600; + 5_000 fee = 2_162_600
    tight = spending(
        node,
        max_sol_total="0",
        max_fee_and_rent_sol="0.002162599",
        token_limits={mint_2022: "10"},
    )
    with pytest.raises(ToolError, match="fee and rent budget"):
        tight.call(
            "transfer_token",
            {"recipient": RECIPIENT, "mint": mint_2022, "amount": "1"},
        )
    assert node.sent == []

    exact = spending(
        node,
        max_sol_total="0",
        max_fee_and_rent_sol="0.002162600",
        token_limits={mint_2022: "10"},
    )
    exact.call(
        "transfer_token", {"recipient": RECIPIENT, "mint": mint_2022, "amount": "1"}
    )
    assert exact.fee_and_rent_lamports_spent == 2_162_600
    assert exact.lamports_sent == 0
    assert len(node.sent) == 1


def test_concurrent_calls_cannot_exceed_fee_and_rent_budget() -> None:
    import threading
    import time

    node = Node()

    def slow_approval(_call: ToolCall) -> bool:
        time.sleep(0.05)
        return True

    # Enough for exactly one classic create_token (1_471_600), not two (2_943_200).
    toolkit = spending(
        node,
        max_sol_total="0",
        max_fee_and_rent_sol="0.002",
        max_transactions=10,
        approve=slow_approval,
    )
    results: list[str] = []

    def create() -> None:
        results.append(toolkit.run("create_token", {}))

    threads = [threading.Thread(target=create) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum("signature" in result for result in results) == 1
    assert toolkit.fee_and_rent_lamports_spent == 1_471_600
    assert toolkit.transactions_sent == 1
    assert len(node.sent) == 1


def test_env_max_fee_and_rent_sol_configuration() -> None:
    from solathon.mcp_server import toolkit_from_env

    secret = WALLET.to_base58_string()
    base_env = {
        "SOLANA_RPC_URL": "http://127.0.0.1:8899",
        "SOLANA_PRIVATE_KEY": secret,
        "SOLATHON_ALLOW_TRANSACTIONS": "1",
        "SOLATHON_MAX_SOL_TOTAL": "0.25",
    }
    defaulted = toolkit_from_env(base_env)
    assert defaulted.max_lamports_total == 250_000_000
    assert defaulted.max_fee_and_rent_lamports == 250_000_000

    overridden = toolkit_from_env(
        {**base_env, "SOLATHON_MAX_FEE_AND_RENT_SOL": "0.005"}
    )
    assert overridden.max_lamports_total == 250_000_000
    assert overridden.max_fee_and_rent_lamports == 5_000_000

    for bad in ("-0.001", "Infinity", "NaN", "not-a-number", ""):
        with pytest.raises((ValueError, TypeError)):
            toolkit_from_env({**base_env, "SOLATHON_MAX_FEE_AND_RENT_SOL": bad})


# --------------------------------------------------------------------------- #
# R3.2: Strict MCP and SolanaToolkit.call() argument validation
# --------------------------------------------------------------------------- #


def test_mcp_server_exposes_identical_strict_schemas_and_rejects_unknown_or_bad_args() -> (
    None
):
    pytest.importorskip("mcp")
    from solathon.mcp_server import _mcp, build_server

    _, mcp_tool_error = _mcp()
    toolkit = spending(Node())
    server = build_server(toolkit)
    mcp_tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    toolkit_tools = {tool.name: tool for tool in toolkit.tools}

    assert set(mcp_tools) == set(toolkit_tools)
    for name, spec in toolkit_tools.items():
        mcp_schema = (
            getattr(mcp_tools[name], "input_schema", None)
            or mcp_tools[name].inputSchema
        )
        assert mcp_schema == spec.input_schema, name

    # Unknown arguments must be rejected rather than silently dropped.
    with pytest.raises(mcp_tool_error):
        asyncio.run(
            server.call_tool(
                "validate_address",
                {"address": str(WALLET.public_key), "extra": 1},
            )
        )

    # Strict types & non-nullable defaults must be enforced by MCP.
    for bad_args in (
        {"decimals": "6"},
        {"decimals": 6.5},
        {"decimals": True},
        {"decimals": None},
    ):
        with pytest.raises(mcp_tool_error):
            asyncio.run(server.call_tool("create_token", bad_args))


def test_toolkit_call_enforces_strict_argument_types_and_shapes() -> None:
    node = Node()
    toolkit = spending(node)

    for bad_container in (["x"], "x", 123, {1: "x"}):
        with pytest.raises(ToolError, match="Bad arguments"):
            toolkit.call("validate_address", bad_container)  # type: ignore[arg-type]

    for bad_args in (
        {"address": None},
        {"address": 123},
    ):
        with pytest.raises(ToolError, match="Bad arguments"):
            toolkit.call("validate_address", bad_args)

    for bad_limit in ("10", 10.5, True, None):
        with pytest.raises(ToolError, match="Bad arguments"):
            toolkit.call("get_recent_transactions", {"limit": bad_limit})

    for bad_decimals in ("6", 6.5, True, None):
        with pytest.raises(ToolError, match="Bad arguments"):
            toolkit.call("create_token", {"decimals": bad_decimals})
    assert node.sent == []


# --------------------------------------------------------------------------- #
# R3.3: Recipient allowlist token-account controller checks
# --------------------------------------------------------------------------- #


def test_allowlist_checks_direct_token_account_controller_and_immutability() -> None:
    from solathon.token import TOKEN_2022_PROGRAM_ID, get_associated_token_address

    alice = Keypair.from_seed(bytes(range(10, 42))).public_key
    stranger = Keypair.from_seed(bytes(range(20, 52))).public_key
    direct_spl = str(Keypair.from_seed(bytes(range(30, 62))).public_key)
    direct_2022_stranger = str(Keypair.from_seed(bytes(range(40, 72))).public_key)
    direct_2022_alice = str(Keypair.from_seed(bytes(range(50, 82))).public_key)
    mint_2022 = str(Keypair.from_seed(bytes(range(60, 92))).public_key)

    node = Node()
    node.accounts[MINT] = _owned_mint()
    node.accounts[direct_spl] = _token_account(alice, 0)
    node.accounts[mint_2022] = _token_2022_mint_with_transfer_fee()
    src_2022 = get_associated_token_address(
        WALLET.public_key, mint_2022, TOKEN_2022_PROGRAM_ID
    )
    node.accounts[str(src_2022)] = _token_2022_account(
        WALLET.public_key, 50_000_000, mint=mint_2022
    )
    node.accounts[direct_2022_stranger] = _token_2022_account(
        stranger, 0, mint=mint_2022, immutable_owner=True
    )
    node.accounts[direct_2022_alice] = _token_2022_account(
        alice, 0, mint=mint_2022, immutable_owner=True
    )

    # 1. Direct Token-2022 token account in allowlist, but controlled by stranger -> refused
    tk1 = spending(
        node,
        token_limits={mint_2022: "10"},
        allowed_recipients=[direct_2022_stranger],
    )
    with pytest.raises(ToolError, match="controlled by"):
        tk1.call(
            "transfer_token",
            {"recipient": direct_2022_stranger, "mint": mint_2022, "amount": "1"},
        )

    # 2. Classic SPL direct token account owned by allowed Alice -> refused (mutable owner)
    tk2 = spending(
        node,
        token_limits={MINT: "10"},
        allowed_recipients=[direct_spl, str(alice)],
    )
    with pytest.raises(ToolError, match="immutable owner"):
        tk2.call(
            "transfer_token",
            {"recipient": direct_spl, "mint": MINT, "amount": "1"},
        )
    with pytest.raises(ToolError, match="immutable owner"):
        tk2.call(
            "mint_tokens",
            {"mint": MINT, "amount": "1", "recipient": direct_spl},
        )
    assert node.sent == []

    # 3. Direct Token-2022 immutable-owner token account owned by allowed Alice -> allowed
    tk3 = spending(
        node,
        token_limits={mint_2022: "10"},
        allowed_recipients=[direct_2022_alice, str(alice)],
    )
    res = tk3.call(
        "transfer_token",
        {"recipient": direct_2022_alice, "mint": mint_2022, "amount": "1"},
    )
    assert res["recipient"] == direct_2022_alice
    assert len(node.sent) == 1


def test_reassigned_ata_is_refused_before_approval_and_budget() -> None:
    alice = Keypair.from_seed(bytes(range(11, 43))).public_key
    stranger = Keypair.from_seed(bytes(range(21, 53))).public_key
    alice_ata = get_associated_token_address(alice, MINT)

    node = Node()
    node.accounts[MINT] = _owned_mint()
    node.accounts[str(alice_ata)] = _token_account(stranger, 0)

    approved: list[ToolCall] = []
    toolkit = spending(
        node,
        token_limits={MINT: "10"},
        allowed_recipients=[str(alice)],
        approve=lambda call: approved.append(call) or True,
    )
    with pytest.raises(ToolError, match="controlled by"):
        toolkit.call(
            "transfer_token",
            {"recipient": str(alice), "mint": MINT, "amount": "1"},
        )
    assert approved == []
    assert toolkit.transactions_sent == 0
    assert toolkit.fee_and_rent_lamports_spent == 0
    assert node.sent == []


def test_mint_tokens_self_wallet_exemption_preserved_with_empty_allowlist() -> None:
    node = Node()
    node.accounts[MINT] = _owned_mint()
    node.accounts[str(WALLET.public_key)] = _account(PublicKey("1" * 32), b"")

    toolkit = spending(node, token_limits={MINT: "10"}, allowed_recipients=[])
    res = toolkit.call(
        "mint_tokens",
        {"mint": MINT, "amount": "2", "recipient": str(WALLET.public_key)},
    )
    assert res["recipient"] == str(WALLET.public_key)
    assert len(node.sent) == 1
