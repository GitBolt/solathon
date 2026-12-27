"""Regression tests for the RPC clients, HTTP transport and WebSocket client."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import websockets

from solathon import Keypair, PublicKey
from solathon.async_client import AsyncClient
from solathon.client import Client
from solathon.core import http as http_module
from solathon.core.http import (
    ResentResponse,
    RPCDecodeError,
    _retry_delay,
    first_signature,
)
from solathon.core.instructions import Instruction, advance_nonce_account, transfer
from solathon.core.rpc import (
    DEFINITE_REJECTION_CODES,
    TransactionStatusError,
    commitment_reached,
    is_definite_rejection,
)
from solathon.core.types import (
    AccountInfo,
    Block,
    RecentPerformanceSamples,
    Supply,
    TransactionElement,
)
from solathon.signature import Signature
from solathon.transaction import Transaction
from solathon.utils import RPCRequestError
from solathon.versioned import MessageV0, VersionedTransaction
from solathon.ws_client import AsyncWebSocketClient, normalize_ws_endpoint

BLOCKHASH = str(PublicKey(bytes([7]) * 32))
FINALIZED = {
    "slot": 5,
    "confirmations": None,
    "err": None,
    "confirmationStatus": "finalized",
}
CONFIRMED = {**FINALIZED, "confirmations": 1, "confirmationStatus": "confirmed"}

# A real v1 (SIMD-0385) transfer from mainnet block height 464480393.
V1_KEYS = [
    "38vRXRrWsvhMKBfRkVKXVMizYTPtv1dU2t24rQ7yfMPQ",
    "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
    "11111111111111111111111111111111",
]
V1_SIGNATURE = "idDv9afNsLD7zw5kVNgG62hWNAiE2FvBP8U4rjoNqFni4PgGhLAtvga9HMH6XNxnwxY5FC7PmuKfLndarXK8FQd"
V1_COMMON = {
    "recentBlockhash": "D38RYJwCDR4WW4m4f6eJadVgEjC97v9kb4vGc1Qxkq1b",
    "transactionConfig": {
        "computeUnitLimit": 150,
        "heapSize": None,
        "loadedAccountsDataSizeLimit": 32768,
        "priorityFee": None,
    },
}
V1_META = {
    "computeUnitsConsumed": 150,
    "costUnits": 1481,
    "err": None,
    "fee": 5000,
    "innerInstructions": [],
    "logMessages": [],
    "postBalances": [15359683000, 375832, 1],
    "postTokenBalances": [],
    "preBalances": [15359689000, 374832, 1],
    "preTokenBalances": [],
    "rewards": [],
    "status": {"Ok": None},
}
V1_MESSAGES = {
    "json": {
        **V1_COMMON,
        "accountKeys": V1_KEYS,
        "header": {
            "numReadonlySignedAccounts": 0,
            "numReadonlyUnsignedAccounts": 1,
            "numRequiredSignatures": 1,
        },
        "instructions": [
            {
                "accounts": [0, 1],
                "data": "3Bxs4ffTu9T19DNF",
                "programIdIndex": 2,
                "stackHeight": 1,
            }
        ],
    },
    "jsonParsed": {
        **V1_COMMON,
        "accountKeys": [
            {
                "pubkey": key,
                "signer": index == 0,
                "source": "transaction",
                "writable": index < 2,
            }
            for index, key in enumerate(V1_KEYS)
        ],
        "instructions": [
            {
                "parsed": {
                    "info": {
                        "destination": V1_KEYS[1],
                        "lamports": 1000,
                        "source": V1_KEYS[0],
                    },
                    "type": "transfer",
                },
                "program": "system",
                "programId": V1_KEYS[2],
                "stackHeight": 1,
            }
        ],
    },
}
V1_WIRE = (
    "gQEAAQwAAACy18xNsrydhyR7hPnBFPldR0sgbw93H3M+w23cc2yn6gEDH77YTCr6p45gzkqYCUnm"
    "+ZuVQpUvym3onlB3e+CHPlN4Uhyxec67hYm1VqLV7JTSSYaC/fm7KvWtZOSRzEFT2gAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAlgAAAACAAAACAgwAAAECAAAA6AMAAAAAAAAj5TnZ6/qD"
    "qjva4Ahyen59ITbZsrjkFjxxC5qIzcGw9M4scHdgz243nBloKbXP8ntjZbJYElGQeMhB0f0pgCcK"
)


def _v1_element(encoding: str) -> dict:
    transaction = (
        [V1_WIRE, "base64"]
        if encoding == "base64"
        else {"signatures": [V1_SIGNATURE], "message": V1_MESSAGES[encoding]}
    )
    return {"version": 1, "meta": V1_META, "transaction": transaction}


def _ok(request: httpx.Request, result) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
    )


class Harness:
    """Run the same call against Client and AsyncClient."""

    def __init__(self, is_async: bool):
        self.is_async = is_async

    def run(self, handler, call, **options):
        transport = httpx.MockTransport(handler)
        options.setdefault("retry_backoff", 0)
        if not self.is_async:
            with httpx.Client(transport=transport) as http_client:
                return call(Client("http://rpc", http_client=http_client, **options))

        async def main():
            async with httpx.AsyncClient(transport=transport) as http_client:
                return await call(
                    AsyncClient("http://rpc", http_client=http_client, **options)
                )

        return asyncio.run(main())

    def capture(self, call, result=None):
        """Return the ``(method, params)`` sent by one call and its result."""
        seen = []

        def handler(request):
            body = json.loads(request.content)
            seen.append((body["method"], body["params"]))
            return _ok(request, result)

        value = self.run(handler, call)
        return seen[0], value


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def harness(request) -> Harness:
    return Harness(request.param)


def _transfer_transaction(payer: Keypair, blockhash: str | None = None) -> Transaction:
    return Transaction(
        signers=[payer],
        recent_blockhash=blockhash,
        instructions=[transfer(payer.public_key, PublicKey(bytes([3]) * 32), 1)],
    )


# --------------------------------------------------------------------------
# Parity
# --------------------------------------------------------------------------


def test_sync_and_async_clients_have_identical_public_signatures():
    def public(cls):
        return {
            name: value
            for name, value in inspect.getmembers(cls, inspect.isfunction)
            if not name.startswith("_")
        }

    sync, async_ = public(Client), public(AsyncClient)
    async_.pop("build_and_send_request_async")
    assert sync.keys() == async_.keys()
    for name in sync:
        assert inspect.signature(sync[name]) == inspect.signature(async_[name]), name
        assert inspect.iscoroutinefunction(async_[name]), name
        assert sync[name].__doc__ and async_[name].__doc__, name

    def init(cls):
        return [
            (p.name, p.kind, p.default)
            for p in inspect.signature(cls.__init__).parameters.values()
        ]

    assert init(Client) == init(AsyncClient)


# --------------------------------------------------------------------------
# RPC methods
# --------------------------------------------------------------------------


def test_new_rpc_wrappers_and_config_keys(harness):
    assert harness.capture(lambda c: c.get_ag_genesis_cert()) == (
        ("getAgGenesisCert", []),
        None,
    )
    ranks = {"epoch": 1, "totalStake": 2, "validators": []}
    assert harness.capture(
        lambda c: c.get_vat_active_set_rank_map(9, "id", min_context_slot=3),
        {"context": {"slot": 1}, "value": ranks},
    ) == (
        ("getVatActiveSetRankMap", [9, {"identity": "id", "minContextSlot": 3}]),
        ranks,
    )
    request, _ = harness.capture(
        lambda c: c.get_leader_schedule(key_by_vote_account=True), {}
    )
    assert request == ("getLeaderSchedule", [None, {"keyByVoteAccount": True}])
    request, _ = harness.capture(lambda c: c.get_transaction("s", min_context_slot=4))
    assert request[1][1]["minContextSlot"] == 4
    request, _ = harness.capture(
        lambda c: c.get_signature_statuses(
            ["s"], commitment="confirmed", min_context_slot=4
        ),
        {"value": [None]},
    )
    assert request == (
        "getSignatureStatuses",
        [["s"], {"commitment": "confirmed", "minContextSlot": 4}],
    )
    request, _ = harness.capture(
        lambda c: c.simulate_transaction("tx", inner_instructions_encoding="json"),
        {"value": {}},
    )
    assert request[1][1]["innerInstructionsEncoding"] == "json"


def test_das_methods_send_object_params(harness):
    owner = PublicKey(bytes([3]) * 32)
    asset = {"id": "asset"}
    assert harness.capture(lambda c: c.get_asset("asset"), asset) == (
        ("getAsset", {"id": "asset"}),
        asset,
    )
    request, _ = harness.capture(lambda c: c.get_asset("a", {"showFungible": True}))
    assert request[1] == {"id": "a", "options": {"showFungible": True}}
    request, _ = harness.capture(lambda c: c.get_asset_proof("a"))
    assert request == ("getAssetProof", {"id": "a"})
    request, _ = harness.capture(lambda c: c.get_assets_by_owner(owner))
    assert request == (
        "getAssetsByOwner",
        {"ownerAddress": str(owner), "limit": 1000, "page": 1},
    )
    request, _ = harness.capture(lambda c: c.get_assets_by_owner(owner, after="x"))
    assert request[1] == {"ownerAddress": str(owner), "limit": 1000, "after": "x"}
    request, _ = harness.capture(
        lambda c: c.search_assets(ownerAddress=owner, tokenType="all")
    )
    assert request == (
        "searchAssets",
        {"ownerAddress": str(owner), "tokenType": "all"},
    )


def test_signature_objects_are_accepted_as_parameters(harness):
    signature = Signature(bytes(range(64)))
    request, _ = harness.capture(lambda c: c.get_transaction(signature))
    assert request[1][0] == str(signature)


def test_removed_scan_method_error_explains_the_alternative(harness):
    def handler(request):
        body = json.loads(request.content)
        error = {"code": -32601, "message": "Method not found"}
        return httpx.Response(200, json={"id": body["id"], "error": error})

    with pytest.raises(RPCRequestError) as caught:
        harness.run(handler, lambda c: c.get_supply())
    assert "Agave 5.0" in caught.value.__notes__[0]


def test_large_account_batches_stay_below_the_agave_body_limit(harness):
    sizes = []

    def handler(request):
        sizes.append(len(request.content))
        return httpx.Response(
            200,
            json=[
                {"id": item["id"], "result": {"value": [None] * len(item["params"][0])}}
                for item in json.loads(request.content)
            ],
        )

    keys = [PublicKey(bytes([255, 255]) + i.to_bytes(30, "big")) for i in range(2500)]
    accounts = harness.run(handler, lambda c: c.get_multiple_accounts_batched(keys))
    assert len(accounts) == 2500
    assert max(sizes) <= 50 * 1024


# --------------------------------------------------------------------------
# Transaction v1 and response models
# --------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["json", "jsonParsed"])
def test_v1_transactions_are_requested_and_parsed_by_default(harness, encoding):
    request, element = harness.capture(
        lambda c: c.get_transaction(V1_SIGNATURE, encoding=encoding),
        {**_v1_element(encoding), "slot": 1, "blockTime": 2},
    )
    assert request[1][1]["maxSupportedTransactionVersion"] == 1

    request, block = harness.capture(
        lambda c: c.get_block(1, encoding=encoding),
        {
            "blockhash": BLOCKHASH,
            "previousBlockhash": BLOCKHASH,
            "parentSlot": 0,
            "transactions": [_v1_element(encoding)],
        },
    )
    assert request[1][1]["maxSupportedTransactionVersion"] == 1
    assert isinstance(block, Block)
    for parsed in (element, block.transactions[0]):
        assert parsed.version == 1
        message = parsed.transaction.message
        assert [str(key) for key in message.account_keys] == V1_KEYS
        assert tuple(message.header) == (1, 0, 1)
        assert message.transaction_config["computeUnitLimit"] == 150
        assert [message.is_account_writable(i) for i in range(3)] == [True, True, False]


def test_v1_base64_transactions_pass_through_and_decode(harness):
    payload = _v1_element("base64")
    _, element = harness.capture(
        lambda c: c.get_transaction(V1_SIGNATURE, encoding="base64"), payload
    )
    assert element == payload
    wire = base64.b64decode(element["transaction"][0])
    assert first_signature(wire) == V1_SIGNATURE
    assert VersionedTransaction.from_buffer(wire).serialize() == wire


def test_json_parsed_header_ignores_lookup_table_accounts():
    def key(byte, signer, writable, source="transaction"):
        return {
            "pubkey": str(PublicKey(bytes([byte]) * 32)),
            "signer": signer,
            "writable": writable,
            "source": source,
        }

    message = TransactionElement(
        {
            "slot": 1,
            "transaction": {
                "signatures": ["s"],
                "message": {
                    "accountKeys": [
                        key(1, True, True),
                        key(2, True, False),
                        key(3, False, True),
                        key(4, False, False),
                        key(5, False, False, "lookupTable"),
                    ],
                    "recentBlockhash": BLOCKHASH,
                    "instructions": [],
                },
            },
            "meta": None,
        }
    ).transaction.message
    assert tuple(message.header) == (2, 1, 1)


def test_models_accept_fields_that_some_nodes_omit():
    account = AccountInfo(
        {"lamports": 1, "owner": "o", "executable": False, "data": ["", "base64"]}
    )
    assert account.rent_epoch is None
    sample = RecentPerformanceSamples(
        {"slot": 1, "numSlots": 1, "numTransactions": 1, "samplePeriodSecs": 60}
    )
    assert sample.num_non_vote_transactions is None
    supply = Supply({"total": 1, "circulating": 1, "nonCirculating": 0})
    assert supply.non_circulating_accounts == []


# --------------------------------------------------------------------------
# HTTP transport
# --------------------------------------------------------------------------


def test_retry_after_supports_http_dates_and_is_capped():
    def delay(value):
        return _retry_delay(0, 0.0, httpx.Response(429, headers={"Retry-After": value}))

    assert delay("3") == 3
    assert delay("86400") == http_module._MAX_RETRY_DELAY
    assert delay("inf") == http_module._MAX_RETRY_DELAY
    soon = datetime.now(UTC) + timedelta(seconds=20)
    assert 15 < delay(format_datetime(soon, usegmt=True)) <= 20
    assert delay("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert delay("nonsense") == 0
    assert _retry_delay(5000, 0.25) == http_module._MAX_RETRY_DELAY


@pytest.mark.parametrize("body", ["<html>Bad gateway</html>", ""])
def test_non_json_success_body_raises_rpc_error(harness, body):
    with pytest.raises(RPCDecodeError, match="non-JSON") as caught:
        harness.run(lambda r: httpx.Response(200, text=body), lambda c: c.get_slot())
    assert isinstance(caught.value, RPCRequestError)
    assert isinstance(caught.value, ValueError)
    assert caught.value.data == body


def test_http_error_keeps_type_and_shows_body(harness):
    with pytest.raises(httpx.HTTPStatusError) as caught:
        harness.run(
            lambda r: httpx.Response(401, text="bad api key"), lambda c: c.get_slot()
        )
    assert "bad api key" in caught.value.__notes__[0]


def test_string_rpc_error_is_reported(harness):
    with pytest.raises(RPCRequestError, match="over quota"):
        harness.run(
            lambda r: httpx.Response(200, json={"id": 1, "error": "over quota"}),
            lambda c: c.get_slot(),
        )


def test_airdrop_is_not_replayed_after_an_ambiguous_failure(harness):
    calls = 0
    outcome = httpx.ReadTimeout("lost response")

    def handler(request):
        nonlocal calls
        calls += 1
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        raise outcome

    with pytest.raises(httpx.ReadTimeout):
        harness.run(handler, lambda c: c.request_airdrop("key", 1), max_retries=3)
    assert calls == 1

    for status_code in (429, 502, 503, 504):
        calls, outcome = 0, status_code
        with pytest.raises(httpx.HTTPStatusError):
            harness.run(handler, lambda c: c.request_airdrop("key", 1), max_retries=3)
        assert calls == 1

    outcome = httpx.ReadTimeout("lost response")

    calls = 0
    with pytest.raises(httpx.ReadTimeout):
        harness.run(handler, lambda c: c.get_slot(), max_retries=3)
    assert calls == 4


@pytest.mark.parametrize("versioned", [False, True])
def test_resent_transaction_that_already_landed_is_a_success(harness, versioned):
    payer = Keypair()
    transaction = _transfer_transaction(payer, BLOCKHASH)
    if versioned:
        transaction = VersionedTransaction(
            MessageV0.compile(payer.public_key, transaction.instructions, BLOCKHASH),
            [payer],
        )
    calls = 0
    lose_first = True

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1 and lose_first:
            raise httpx.ReadTimeout("lost response")
        error = {
            "code": -32002,
            "message": "Transaction simulation failed",
            "data": {"err": "AlreadyProcessed"},
        }
        body = json.loads(request.content)
        return httpx.Response(200, json={"id": body["id"], "error": error})

    signature = harness.run(
        handler, lambda c: c.send_transaction(transaction), max_retries=1
    )
    first = transaction.signatures[0]
    raw = first if isinstance(first, bytes) else first.signature
    assert signature == str(Signature(raw))

    # Without a resend by this client the error still reaches the caller.
    calls, lose_first = 0, False
    with pytest.raises(RPCRequestError):
        harness.run(handler, lambda c: c.send_transaction(transaction), max_retries=1)


def test_batch_wide_and_partial_failures_raise_rpc_errors(harness):
    def call(client):
        return client.send_batch([("getSlot", None), ("getHealth", None)])

    refused = {"id": None, "error": {"code": -32600, "message": "batch too large"}}
    with pytest.raises(RPCRequestError, match="batch too large"):
        harness.run(lambda r: httpx.Response(200, json=refused), call)
    with pytest.raises(RPCRequestError, match="batch too large"):
        harness.run(lambda r: httpx.Response(200, json=[refused]), call)

    def partial(request):
        first = json.loads(request.content)[0]
        return httpx.Response(200, json=[{"id": first["id"], "result": 1}])

    with pytest.raises(RPCRequestError, match="missing results"):
        harness.run(partial, call)


def test_owned_client_can_be_entered_again_after_close():
    client = Client("http://localhost")
    for _ in range(2):
        with client:
            assert not client.http.client.is_closed
        assert client.http.client.is_closed

    async def main():
        async_client = AsyncClient("http://localhost")
        for _ in range(2):
            async with async_client:
                assert not async_client.http.client.is_closed
            assert async_client.http.client.is_closed

    asyncio.run(main())


# --------------------------------------------------------------------------
# Sending and confirming
# --------------------------------------------------------------------------


def _node(statuses, heights=(), sent=None):
    """Serve scripted signature statuses and block heights."""
    statuses, heights = iter(statuses), iter(heights)

    def handler(request):
        body = json.loads(request.content)
        method = body["method"]
        if method == "getSignatureStatuses":
            status = next(statuses)
            if isinstance(status, httpx.Response):
                return status
            if isinstance(status, Exception):
                raise status
            return _ok(request, {"context": {"slot": 1}, "value": [status]})
        if method == "getBlockHeight":
            return _ok(request, next(heights))
        if method == "getLatestBlockhash":
            value = {"blockhash": BLOCKHASH, "lastValidBlockHeight": 10}
            return _ok(request, {"context": {"slot": 1}, "value": value})
        if method == "simulateTransaction":
            return _ok(request, {"value": {"err": None, "unitsConsumed": 100}})
        assert method == "sendTransaction"
        sent.append(body["params"][0])
        return _ok(request, first_signature(base64.b64decode(sent[-1])))

    return handler


def _confirm(client, **kwargs):
    options = {"last_valid_block_height": 10, "timeout": None, "poll_interval": 0}
    return client.confirm_transaction("sig", **{**options, **kwargs})


def test_landing_between_status_and_height_checks_is_not_expiry(harness):
    assert harness.run(_node([None, FINALIZED], [11]), _confirm) == FINALIZED


def test_landed_transaction_is_not_expired_while_awaiting_finality(harness):
    status = harness.run(
        _node([CONFIRMED, CONFIRMED, FINALIZED], [11, 11, 11]), _confirm
    )
    assert status == FINALIZED


def test_dropped_transaction_expires(harness):
    with pytest.raises(RPCRequestError, match="expired"):
        harness.run(_node([CONFIRMED, None, None], [11]), _confirm)


def test_failed_transaction_raises_its_error(harness):
    failed = {**FINALIZED, "err": {"InstructionError": [0, "Custom"]}}
    with pytest.raises(RPCRequestError, match="failed") as caught:
        harness.run(_node([failed]), _confirm)
    assert caught.value.data == failed["err"]


def test_confirmation_survives_transient_polling_failures(harness):
    flaky = [
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.ReadTimeout("slow"),
        httpx.Response(200, text="<html>"),
        FINALIZED,
    ]
    assert harness.run(_node(flaky), _confirm) == FINALIZED


def test_confirmation_gives_up_on_a_dead_endpoint_and_names_the_signature(harness):
    with pytest.raises(httpx.ConnectError) as caught:
        harness.run(
            _node([httpx.ConnectError("down") for _ in range(5)]),
            _confirm,
        )
    assert "transaction sig is unknown" in caught.value.__notes__[0]


def test_confirmation_timeout_does_not_oversleep(harness):
    with pytest.raises(RPCRequestError, match="before timeout"):
        harness.run(
            _node([None] * 5),
            lambda c: _confirm(
                c, last_valid_block_height=None, timeout=0.05, poll_interval=3600
            ),
        )


@pytest.mark.parametrize("replace", [False, True])
def test_simulation_leaves_no_blockhash_on_the_callers_transaction(harness, replace):
    transaction = _transfer_transaction(Keypair())
    harness.run(
        _node([]),
        lambda c: c.simulate_transaction(transaction, replace_recent_blockhash=replace),
    )
    assert transaction.recent_blockhash is None


@pytest.mark.parametrize("name", ["send_transaction", "send_and_confirm_transaction"])
def test_transaction_can_be_sent_after_estimating_compute_units(harness, name):
    transaction = _transfer_transaction(Keypair())
    sent = []
    handler = _node([FINALIZED], sent=sent)
    assert harness.run(handler, lambda c: c.estimate_compute_units(transaction)) == 111
    result = harness.run(handler, lambda c: getattr(c, name)(transaction))
    assert result == first_signature(transaction.serialize())
    assert transaction.recent_blockhash == BLOCKHASH
    assert len(sent) == 1


def test_versioned_durable_nonce_can_be_confirmed_with_a_timeout(harness):
    payer = Keypair()
    message = MessageV0.compile(
        payer.public_key,
        [
            advance_nonce_account(PublicKey(bytes([4]) * 32), payer.public_key),
            transfer(payer.public_key, PublicKey(bytes([3]) * 32), 1),
        ],
        BLOCKHASH,
    )
    sent = []

    def send(client, **kwargs):
        return client.send_and_confirm_transaction(
            VersionedTransaction(message, [payer]), **kwargs
        )

    with pytest.raises(ValueError, match="finite timeout"):
        harness.run(_node([]), send)
    signature = harness.run(_node([FINALIZED], sent=sent), lambda c: send(c, timeout=5))
    assert signature == first_signature(base64.b64decode(sent[0]))
    assert len(sent) == 1


@pytest.mark.parametrize("trailing", [b"", b"\0"], ids=["exact", "trailing"])
@pytest.mark.parametrize("versioned", [False, True])
def test_expiry_height_is_rejected_when_the_first_instruction_advances_a_nonce(
    harness, versioned, trailing
):
    payer = Keypair()
    advance = advance_nonce_account(PublicKey(bytes([4]) * 32), payer.public_key)
    instructions = [
        Instruction(
            keys=advance.keys,
            program_id=advance.program_id,
            data=bytes(advance.data) + trailing,
        ),
        transfer(payer.public_key, PublicKey(bytes([3]) * 32), 1),
    ]
    if versioned:
        message = MessageV0.compile(payer.public_key, instructions, BLOCKHASH)
        transaction = VersionedTransaction(message, [payer])
    else:
        transaction = Transaction(
            signers=[payer], recent_blockhash=BLOCKHASH, instructions=instructions
        )

    def refuse(request):
        raise AssertionError("no request may be made")

    with pytest.raises(ValueError, match="does not apply to durable-nonce"):
        harness.run(refuse, _pay(transaction, timeout=5))
    for timeout in (None, float("inf")):
        with pytest.raises(ValueError, match="finite timeout"):
            harness.run(
                refuse,
                _pay(transaction, last_valid_block_height=None, timeout=timeout),
            )


def test_nonce_advance_with_a_fetched_blockhash_still_expires(harness):
    """With an ordinary recent blockhash the cluster applies the height limit."""
    payer = Keypair()
    nonce = PublicKey(bytes([4]) * 32)
    transaction = Transaction(
        signers=[payer], instructions=[advance_nonce_account(nonce, payer.public_key)]
    )
    with pytest.raises(TransactionStatusError, match="expired"):
        harness.run(
            _node([None, None], [11], sent=[]),
            _pay(transaction, last_valid_block_height=None),
        )


# --------------------------------------------------------------------------
# Unknown outcomes after submission
# --------------------------------------------------------------------------


def _payment(blockhash: str | None = None) -> tuple[Transaction, str]:
    """Return a signed transfer and its signature."""
    transaction = _transfer_transaction(Keypair(), blockhash or BLOCKHASH)
    transaction.sign()
    signature = first_signature(transaction.serialize())
    transaction.recent_blockhash = blockhash
    return transaction, signature


def _submit(outcomes, statuses, heights=(), sent=None):
    """Like ``_node``, but ``sendTransaction`` follows scripted outcomes."""
    node = _node(statuses, heights, sent=[])
    outcomes = iter(outcomes)
    sent = [] if sent is None else sent

    def handler(request):
        body = json.loads(request.content)
        if body["method"] != "sendTransaction":
            return node(request)
        sent.append(body["params"][0])
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, dict):
            return httpx.Response(200, json={"id": body["id"], **outcome})
        status_code, text = outcome
        return httpx.Response(status_code, text=text)

    return handler


def _pay(transaction, **kwargs):
    options = {"last_valid_block_height": 10, "poll_interval": 0, **kwargs}
    return lambda c: c.send_and_confirm_transaction(transaction, **options)


REJECTED = {
    "error": {
        "code": -32002,
        "message": "Transaction simulation failed",
        "data": {"err": "InsufficientFundsForFee"},
    }
}


@pytest.mark.parametrize(
    "arguments",
    [
        {"timeout": -1},
        {"timeout": float("nan")},
        {"poll_interval": -1},
        {"poll_interval": float("inf")},
        {"commitment": "max"},
        {"last_valid_block_height": -1},
        {"last_valid_block_height": "10"},
        {"options": {"encoding": "base58"}},
    ],
)
def test_send_and_confirm_validates_before_any_request(harness, arguments):
    requests = []

    def handler(request):
        requests.append(request)
        raise AssertionError("no request may be made")

    transaction, _ = _payment(BLOCKHASH)
    with pytest.raises(ValueError):
        harness.run(handler, _pay(transaction, **arguments))
    assert requests == []


def test_expiry_height_is_rejected_when_the_client_fetches_the_blockhash(harness):
    def handler(request):
        raise AssertionError("no request may be made")

    transaction = _transfer_transaction(Keypair())
    with pytest.raises(ValueError, match="matching recent blockhash"):
        harness.run(handler, _pay(transaction, last_valid_block_height=100))


def test_unrelated_returned_signature_is_an_error(harness):
    transaction, signature = _payment(BLOCKHASH)
    handler = _submit([{"result": "wrong"}], [FINALIZED])
    with pytest.raises(TransactionStatusError, match="unknown") as caught:
        harness.run(handler, _pay(transaction))
    assert caught.value.signature == signature
    assert signature in str(caught.value) and "wrong" in str(caught.value)


@pytest.mark.parametrize(
    "outcome",
    [
        httpx.ReadTimeout("lost"),
        httpx.RemoteProtocolError("reset"),
        (502, "bad gateway"),
        (429, ""),
        (200, "<html>"),
        {},
        {"result": None},
    ],
    ids=["timeout", "reset", "502", "429", "html", "no-result", "null"],
)
@pytest.mark.parametrize("clean", [True, False])
def test_lost_submission_response_is_tracked_by_local_signature(
    harness, outcome, clean
):
    transaction, signature = _payment(BLOCKHASH)
    sent = []
    result = harness.run(
        _submit([outcome], [None, FINALIZED], [5], sent),
        _pay(transaction),
        clean_response=clean,
    )
    assert result == signature
    assert len(sent) == 1


def test_lost_submission_that_never_confirms_carries_the_signature(harness):
    transaction, signature = _payment(BLOCKHASH)
    lost = httpx.ReadTimeout("lost")
    with pytest.raises(TransactionStatusError, match="expired") as caught:
        harness.run(_submit([lost], [None, None], [11]), _pay(transaction))
    assert caught.value.signature == signature
    assert caught.value.__cause__ is lost

    down = [httpx.ConnectError("down") for _ in range(5)]
    with pytest.raises(TransactionStatusError, match="unknown") as caught:
        harness.run(_submit([lost], down), _pay(transaction))
    assert caught.value.signature == signature
    assert signature in str(caught.value)


def _rpc_error(code, data=None):
    return {"error": {"code": code, "message": "refused", "data": data}}


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.parametrize(
    "outcome",
    [
        _rpc_error(-32603),
        _rpc_error(-32000, {"err": "Custom"}),
        _rpc_error(None),
        _rpc_error(-32002, {"err": "AlreadyProcessed"}),
        {"error": "overloaded"},
    ],
    ids=["internal", "provider-code", "no-code", "already-processed", "text"],
)
def test_ambiguous_node_error_is_tracked_by_local_signature(harness, outcome, clean):
    transaction, signature = _payment(BLOCKHASH)
    sent = []
    result = harness.run(
        _submit([outcome], [None, FINALIZED], [5], sent),
        _pay(transaction),
        clean_response=clean,
    )
    assert result == signature
    assert len(sent) == 1

    with pytest.raises(TransactionStatusError, match="expired") as caught:
        harness.run(
            _submit([outcome], [None, None], [11]),
            _pay(transaction),
            clean_response=clean,
        )
    assert caught.value.signature == signature
    assert isinstance(caught.value.__cause__, RPCRequestError)


@pytest.mark.parametrize("code", sorted(DEFINITE_REJECTION_CODES))
def test_definite_rejection_only_holds_for_the_first_attempt(harness, code):
    transaction, signature = _payment(BLOCKHASH)
    refused = _rpc_error(code)
    with pytest.raises(RPCRequestError, match="refused") as caught:
        harness.run(_submit([refused], []), _pay(transaction), max_retries=1)
    assert caught.value.code == code

    for lost in (httpx.ReadTimeout("lost"), (503, "")):
        result = harness.run(
            _submit([lost, refused], [FINALIZED]), _pay(transaction), max_retries=1
        )
        assert result == signature


def test_is_definite_rejection_classifies_errors():
    assert DEFINITE_REJECTION_CODES == {
        *(-32002, -32003, -32005, -32006, -32013),
        *(-32600, -32601, -32602),
    }
    for code in DEFINITE_REJECTION_CODES:
        assert is_definite_rejection(RPCRequestError("no", code=code))
        for response, expected in (({}, True), (ResentResponse(), False)):
            error = RPCRequestError("no", code=code, response=response)
            assert is_definite_rejection(error) is expected
    for error in (
        RPCRequestError("no"),
        RPCRequestError("no", code=-32603),
        RPCRequestError("no", code=-32002, data={"err": "AlreadyProcessed"}),
        RPCDecodeError("no", code=-32002),
        TransactionStatusError("unknown", "sig", code=-32005),
        httpx.ReadTimeout("lost"),
        ValueError("no"),
        KeyboardInterrupt(),
    ):
        assert not is_definite_rejection(error)


@pytest.mark.parametrize("clean", [True, False])
def test_node_rejection_is_raised_without_polling(harness, clean):
    transaction, _ = _payment(BLOCKHASH)
    with pytest.raises(RPCRequestError) as caught:
        harness.run(_submit([REJECTED], []), _pay(transaction), clean_response=clean)
    assert caught.value.data == {"err": "InsufficientFundsForFee"}


@pytest.mark.parametrize(
    "outcome", [httpx.ConnectError("refused"), (401, "")], ids=["down", "401"]
)
def test_request_that_was_never_accepted_is_a_clean_failure(harness, outcome):
    transaction, _ = _payment(BLOCKHASH)
    with pytest.raises(httpx.HTTPError):
        harness.run(_submit([outcome], []), _pay(transaction))


@pytest.mark.parametrize("clean", [True, False])
def test_rejection_after_an_ambiguous_attempt_is_not_definite(harness, clean):
    transaction, signature = _payment(BLOCKHASH)
    outcomes = [httpx.ReadTimeout("lost"), REJECTED]
    result = harness.run(
        _submit(outcomes, [FINALIZED]),
        _pay(transaction),
        max_retries=1,
        clean_response=clean,
    )
    assert result == signature

    # A refused connection cannot have delivered it, so the rejection stands.
    outcomes = [httpx.ConnectError("refused"), REJECTED]
    with pytest.raises(RPCRequestError, match="simulation failed"):
        harness.run(
            _submit(outcomes, []),
            _pay(transaction),
            max_retries=1,
            clean_response=clean,
        )


def test_failure_below_the_requested_commitment_is_provisional(harness):
    provisional = {**CONFIRMED, "confirmationStatus": "processed", "err": "Fork"}
    assert harness.run(_node([provisional, FINALIZED]), _confirm) == FINALIZED
    with pytest.raises(TransactionStatusError, match="failed") as caught:
        harness.run(_node([provisional]), lambda c: _confirm(c, commitment="processed"))
    assert caught.value.signature == "sig"


def test_commitment_must_be_reported_explicitly():
    assert not commitment_reached({"slot": 1}, "processed")
    assert not commitment_reached({"confirmationStatus": "bogus"}, "processed")
    assert not commitment_reached(
        {"confirmationStatus": "bogus", "confirmations": None}, "processed"
    )
    assert not commitment_reached({"confirmations": True}, "processed")
    assert commitment_reached(
        {"confirmationStatus": None, "confirmations": None}, "finalized"
    )
    assert commitment_reached({"confirmations": None}, "finalized")
    assert commitment_reached({"confirmations": 3}, "confirmed")
    assert not commitment_reached({"confirmations": 0}, "confirmed")
    assert commitment_reached(
        {"confirmationStatus": "finalized", "confirmations": None}, "finalized"
    )


MALFORMED_STATUS_RESULTS = {
    "no-err": {"value": [{"slot": 1, "confirmationStatus": "finalized"}]},
    "no-commitment": {"value": [{"slot": 1, "err": None}]},
    "unknown-commitment": {"value": [{**FINALIZED, "confirmationStatus": "bogus"}]},
    "no-slot-or-err": {"value": [{}]},
    "text-entry": {"value": ["finalized"]},
    "empty": {"value": []},
    "two": {"value": [None, None]},
    "null-value": {"value": None},
    "no-value": {"context": {"slot": 1}},
    "null-result": None,
    "bare-list": [None],
}


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.parametrize(
    "result", MALFORMED_STATUS_RESULTS.values(), ids=MALFORMED_STATUS_RESULTS
)
def test_malformed_status_reply_is_a_failed_poll(harness, result, clean):
    polls = 0
    bad_polls = 1

    def handler(request):
        nonlocal polls
        # A block height request would mean the reply was read as "absent".
        assert json.loads(request.content)["method"] == "getSignatureStatuses"
        polls += 1
        good = {"context": {"slot": 1}, "value": [FINALIZED]}
        return _ok(request, result if polls <= bad_polls else good)

    status = harness.run(handler, _confirm, clean_response=clean)
    assert (status, polls) == (FINALIZED, 2)

    polls, bad_polls = 0, 100
    with pytest.raises(RPCRequestError, match="invalid signature status") as caught:
        harness.run(handler, _confirm, clean_response=clean)
    assert polls == 5
    assert "transaction sig is unknown" in caught.value.__notes__[0]


def test_malformed_status_after_sending_carries_the_signature(harness):
    transaction, signature = _payment(BLOCKHASH)
    no_err = {"slot": 1, "confirmationStatus": "finalized", "status": {"Err": "x"}}
    outcome = {"result": signature}
    with pytest.raises(TransactionStatusError, match="is unknown") as caught:
        harness.run(_submit([outcome], [no_err] * 5), _pay(transaction))
    assert caught.value.signature == signature


def test_malformed_recheck_does_not_expire_the_transaction(harness):
    status = harness.run(_node([None, {"slot": 1}, FINALIZED], [11]), _confirm)
    assert status == FINALIZED


@pytest.mark.parametrize("commitment", ["processed", "confirmed", "finalized"])
def test_expiry_uses_the_finalized_block_height(harness, commitment):
    node = _node([None, None, CONFIRMED | {"confirmationStatus": commitment}])
    heights = []

    def handler(request):
        body = json.loads(request.content)
        if body["method"] != "getBlockHeight":
            return node(request)
        heights.append(body["params"])
        # The provisional chain is past the last valid height; the final one is not.
        finalized = body["params"] == [{"commitment": "finalized"}]
        return _ok(request, 10 if finalized else 11)

    harness.run(handler, lambda c: _confirm(c, commitment=commitment))
    assert heights == [[{"commitment": "finalized"}]] * 2


def test_expiry_does_not_claim_the_transaction_never_landed(harness):
    with pytest.raises(TransactionStatusError) as caught:
        harness.run(_node([None, None], [11]), _confirm)
    message = str(caught.value)
    assert "no record of the signature" in message
    assert "check the signature before paying again" in message
    assert caught.value.data == {"blockHeight": 11, "lastValidBlockHeight": 10}


# --------------------------------------------------------------------------
# WebSocket client
# --------------------------------------------------------------------------


@asynccontextmanager
async def _pubsub(handler, **options):
    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with AsyncWebSocketClient(f"ws://127.0.0.1:{port}", **options) as client:
            yield client


def _reply(message, result) -> str:
    return json.dumps(
        {"jsonrpc": "2.0", "id": json.loads(message)["id"], "result": result}
    )


def _notify(sub_id, result) -> str:
    params = {"subscription": sub_id, "result": result}
    return json.dumps({"jsonrpc": "2.0", "method": "x", "params": params})


def _run_ws(coroutine):
    async def main():
        async with asyncio.timeout(5):
            await coroutine

    asyncio.run(main())


@pytest.mark.parametrize("code", [1000, 1011])
def test_ws_server_close_wakes_all_readers_and_later_reads(code):
    async def server(ws):
        await ws.send(_reply(await ws.recv(), 1))
        await ws.recv()
        await ws.close(code)

    async def main():
        async with _pubsub(server) as client:
            sub = await client.slot_subscribe()
            readers = [asyncio.create_task(sub.recv()) for _ in range(2)]
            pending = asyncio.create_task(client.root_subscribe())
            results = await asyncio.gather(*readers, pending, return_exceptions=True)
            assert all(isinstance(item, RPCRequestError) for item in results)
            with pytest.raises(RPCRequestError, match="connection lost"):
                await sub.recv()
            assert not client.is_connected

    _run_ws(main())


def test_ws_reconnects_and_stale_unsubscribe_spares_the_new_subscription():
    connections = []

    async def server(ws):
        connections.append([])
        async for message in ws:
            connections[-1].append(json.loads(message)["method"])
            await ws.send(_reply(message, 1))
            if len(connections) == 1:
                return
            await ws.send(_notify(1, "fresh"))

    async def main():
        async with _pubsub(server) as client:
            old = await client.slot_subscribe()
            with pytest.raises(RPCRequestError):
                await old.recv()
            new = await client.slot_subscribe()
            assert await old.unsubscribe() is True
            assert await new.recv() == "fresh"
            assert connections == [["slotSubscribe"], ["slotSubscribe"]]

    _run_ws(main())


def test_ws_concurrent_first_subscribes_share_one_connection():
    connections = 0

    async def server(ws):
        nonlocal connections
        connections += 1
        sub_id = 0
        async for message in ws:
            sub_id += 1
            await ws.send(_reply(message, sub_id))

    async def main():
        async with websockets.serve(server, "127.0.0.1", 0) as running:
            port = running.sockets[0].getsockname()[1]
            client = AsyncWebSocketClient(f"ws://127.0.0.1:{port}")
            subs = await asyncio.gather(
                client.slot_subscribe(), client.root_subscribe()
            )
            assert {sub.subscription_id for sub in subs} == {1, 2}
            await client.close()
        assert connections == 1

    _run_ws(main())


def test_ws_early_notifications_are_kept_but_stale_ones_are_not_buffered():
    async def server(ws):
        message = await ws.recv()
        await ws.send("not json")
        await ws.send(_notify(1, "early"))
        await ws.send(_reply(message, 1))
        await ws.send(_notify(1, "second"))
        message = await ws.recv()
        for _ in range(50):
            await ws.send(_notify(1, "late"))
        await ws.send(_reply(message, True))
        await ws.wait_closed()

    async def main():
        async with _pubsub(server) as client:
            sub = await client.slot_subscribe()
            assert await sub.recv() == "early"
            assert await sub.recv() == "second"
            assert await sub.unsubscribe() is True
            assert client._early_notifications == {}

    _run_ws(main())


def test_ws_cancelled_subscribe_is_unsubscribed():
    methods = []

    async def main():
        release = asyncio.Event()
        unsubscribed = asyncio.Event()

        async def server(ws):
            async for message in ws:
                method = json.loads(message)["method"]
                methods.append(method)
                if method == "slotSubscribe":
                    await release.wait()
                    await ws.send(_reply(message, 1))
                else:
                    await ws.send(_reply(message, True))
                    unsubscribed.set()

        async with _pubsub(server) as client:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await client.slot_subscribe()
            release.set()
            await unsubscribed.wait()
            assert client._subscriptions == {}
        assert methods == ["slotSubscribe", "slotUnsubscribe"]

    _run_ws(main())


def test_ws_unsubscribe_does_not_hang_on_a_silent_server():
    async def server(ws):
        await ws.send(_reply(await ws.recv(), 1))
        await ws.wait_closed()

    async def main():
        async with _pubsub(server, close_timeout=0.05) as client:
            sub = await client.slot_subscribe()
            assert await sub.unsubscribe() is False

    _run_ws(main())


def test_ws_bounded_queue_keeps_the_newest_notifications():
    async def server(ws):
        await ws.send(_reply(await ws.recv(), 1))
        for number in range(10):
            await ws.send(_notify(1, number))
        await ws.send(_reply(await ws.recv(), 2))
        await ws.wait_closed()

    async def main():
        async with _pubsub(server, max_queue_size=3) as client:
            sub = await client.slot_subscribe()
            await client.root_subscribe()  # Everything before this was received.
            assert [await sub.recv() for _ in range(3)] == [7, 8, 9]

    _run_ws(main())


def test_ws_confirm_signature_reports_a_closed_connection():
    async def server(ws):
        await ws.send(_reply(await ws.recv(), 1))
        await ws.wait_closed()

    async def main():
        async with _pubsub(server) as client:
            waiter = asyncio.create_task(client.confirm_signature("sig"))
            while not client._subscriptions:
                await asyncio.sleep(0.001)
            await asyncio.sleep(0.01)
            await client.close()
            with pytest.raises(RPCRequestError, match="closed before"):
                await waiter

    _run_ws(main())


def test_ws_block_and_account_subscription_config():
    seen = []

    async def server(ws):
        async for message in ws:
            seen.append(json.loads(message)["params"])
            await ws.send(_reply(message, len(seen)))

    async def main():
        async with _pubsub(server) as client:
            await client.block_subscribe()
            await client.account_subscribe("key", data_slice={"offset": 0, "length": 0})
        assert seen[0][1]["maxSupportedTransactionVersion"] == 1
        assert seen[1][1]["dataSlice"] == {"offset": 0, "length": 0}

    _run_ws(main())


def test_ws_url_conversion_keeps_ports_paths_queries_and_credentials():
    cases = {
        "https://rpc.example:8443/v1/key?api-key=a%2Fb": (
            "wss://rpc.example:8443/v1/key?api-key=a%2Fb"
        ),
        "http://user:pass@localhost:8899/x": "ws://user:pass@localhost:8900/x",
        "http://[::1]:8899": "ws://[::1]:8900",
        "https://rpc.example:8899": "wss://rpc.example:8899",
    }
    for endpoint, expected in cases.items():
        assert normalize_ws_endpoint(endpoint) == expected
