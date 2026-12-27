"""High-level helpers: request plans driven with scripted RPC responses.

The plans are generators of ``(method, params)`` requests, so they are tested
without HTTP by answering each request from a script. Live coverage against a
real validator is in ``tests/test_live_validator.py``.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from solathon import AsyncClient, Client, Keypair, PublicKey
from solathon import actions as A
from solathon.core.base58 import b58encode_str
from solathon.core.compute_budget import (
    COMPUTE_BUDGET_PROGRAM_ID,
    set_compute_unit_limit,
    set_compute_unit_price,
)
from solathon.core.instructions import (
    MEMO_PROGRAM_ID,
    AccountMeta,
    Instruction,
    create_memo,
    transfer,
)
from solathon.core.layouts import SYSTEM_PROGRAM_ID
from solathon.token import (
    ASSOCIATED_TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    get_associated_token_address,
)
from solathon.transaction import Transaction
from solathon.utils import RPCRequestError
from solathon.versioned import VersionedTransaction

BLOCKHASH = "4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi"
SENDER = Keypair.from_seed(bytes(range(32)))
RECIPIENT = PublicKey("B3BhJ1nvPvEhx3hq3nfK8hx4WYcKZdbhavSobZEA44ai")
MINT = PublicKey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")

Handler = Callable[[str, Any], Any]


def drive(plan: Any, handler: Handler) -> tuple[Any, list[tuple[str, Any]]]:
    """Run a plan, answering each request with ``handler(method, params)``."""
    calls: list[tuple[str, Any]] = []
    try:
        operation = next(plan)
        while True:
            calls.append(operation)
            try:
                result = None if operation[0] == "sleep" else handler(*operation)
            except Exception as error:
                operation = plan.throw(error)
            else:
                operation = plan.send(result)
    except StopIteration as done:
        return done.value, calls


class Chain:
    """A scripted cluster: confirms a transaction after ``land_after`` polls."""

    def __init__(
        self,
        *,
        units: int = 450,
        sim_err: Any = None,
        land_after: int = 1,
        status_err: Any = None,
        height: int = 100,
        fees: list[int] | None = None,
        accounts: dict[str, dict[str, Any] | None] | None = None,
    ) -> None:
        self.units = units
        self.sim_err = sim_err
        self.land_after = land_after
        self.status_err = status_err
        self.height = height
        self.fees = fees or []
        self.accounts = accounts or {}
        self.polls = 0
        self.sent: list[bytes] = []
        self.simulated: list[bytes] = []
        self.calls: list[tuple[str, Any]] = []

    def __call__(self, method: str, params: Any) -> Any:
        self.calls.append((method, params))
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": BLOCKHASH, "lastValidBlockHeight": 150}}
        if method == "getRecentPrioritizationFees":
            return [
                {"slot": i, "prioritizationFee": fee} for i, fee in enumerate(self.fees)
            ]
        if method == "simulateTransaction":
            self.simulated.append(base64.b64decode(params[0]))
            return {
                "value": {
                    "err": self.sim_err,
                    "logs": ["Program log: boom"] if self.sim_err else [],
                    "unitsConsumed": self.units,
                }
            }
        if method == "sendTransaction":
            self.sent.append(base64.b64decode(params[0]))
            return "signature-from-node"
        if method == "getSignatureStatuses":
            self.polls += 1
            if self.polls < self.land_after:
                return {"value": [None]}
            return {
                "value": [{"err": self.status_err, "confirmationStatus": "confirmed"}]
            }
        if method == "getBlockHeight":
            return self.height
        if method == "getMultipleAccounts":
            return {"value": [self.accounts.get(address) for address in params[0]]}
        raise AssertionError(f"unexpected RPC method {method}")


def instructions_of(wire: bytes) -> list[tuple[PublicKey, bytes]]:
    transaction = Transaction.from_buffer(wire)
    return [(ix.program_id, bytes(ix.data)) for ix in transaction.instructions]


def u32(value: int) -> bytes:
    return value.to_bytes(4, "little")


def u64(value: int) -> bytes:
    return value.to_bytes(8, "little")


# --------------------------------------------------------------------------- #
# send_instructions
# --------------------------------------------------------------------------- #


def test_transfer_sol_sizes_compute_units_signs_and_confirms() -> None:
    chain = Chain(units=450)
    signature, calls = drive(
        A.transfer_sol_plan(SENDER, RECIPIENT, sol="0.5", memo="rent"), chain
    )
    methods = [method for method, _ in calls]
    assert methods == [
        "getLatestBlockhash",
        "simulateTransaction",
        "sendTransaction",
        "getSignatureStatuses",
    ]
    (wire,) = chain.sent
    transaction = Transaction.from_buffer(wire)
    assert transaction.verify_signatures()
    assert instructions_of(wire) == [
        (COMPUTE_BUDGET_PROGRAM_ID, b"\x02" + u32(595)),  # ceil(450 * 1.1) + 100
        (SYSTEM_PROGRAM_ID, u32(2) + u64(500_000_000)),
        (MEMO_PROGRAM_ID, b"rent"),
    ]
    # The simulated draft carried the maximum limit and no signature.
    draft = instructions_of(chain.simulated[0])
    assert draft[0] == (COMPUTE_BUDGET_PROGRAM_ID, b"\x02" + u32(1_400_000))
    # Preflight is skipped only because the simulation already ran.
    assert calls[2][1][1]["skipPreflight"] is True
    assert calls[2][1][1]["maxRetries"] == 0


def test_signature_is_the_first_signature_of_the_sent_bytes() -> None:
    chain = Chain()
    signature, _ = drive(A.transfer_sol_plan(SENDER, RECIPIENT, lamports=1), chain)
    from solathon.core.base58 import b58encode_str

    assert signature == b58encode_str(chain.sent[0][1:65])


def test_simulation_failure_raises_before_anything_is_sent() -> None:
    chain = Chain(sim_err={"InstructionError": [0, {"Custom": 1}]})
    with pytest.raises(A.SimulationError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), chain)
    assert chain.sent == []
    assert error.value.logs == ["Program log: boom"]
    assert "Program log: boom" in str(error.value)
    assert isinstance(error.value, RPCRequestError)


def test_simulation_error_explains_an_unfunded_fee_payer() -> None:
    chain = Chain(sim_err="AccountNotFound")
    with pytest.raises(A.SimulationError, match="fee payer has no SOL"):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), chain)


def test_on_chain_failure_is_reported_with_the_signature() -> None:
    chain = Chain(status_err={"InstructionError": [0, "Custom"]})
    with pytest.raises(A.TransactionFailedError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), chain)
    assert len(chain.sent) == 1
    assert error.value.signature in str(error.value)


def test_expiry_is_detected_from_block_height_and_never_resigned() -> None:
    chain = Chain(land_after=10**9, height=151)
    with pytest.raises(A.TransactionExpiredError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), chain)
    # Expiry is strong evidence, not proof: the message must not tell the
    # caller that paying again is safe without a check.
    assert "safe" not in str(error.value)
    assert "Before paying again" in str(error.value)
    assert error.value.signature in str(error.value)
    assert len({bytes(wire) for wire in chain.sent}) == 1
    # Expiry is judged against the finalized height, with a history search.
    assert ("getBlockHeight", [{"commitment": "finalized"}]) in chain.calls
    status_config = next(p for m, p in chain.calls if m == "getSignatureStatuses")[1]
    assert status_config == {"searchTransactionHistory": True}


def test_a_transaction_that_lands_at_the_expiry_boundary_is_not_lost() -> None:
    # First poll: unknown. Height is past expiry. The re-check finds it landed.
    chain = Chain(land_after=2, height=151)
    signature, calls = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), chain)
    assert signature
    assert [m for m, _ in calls].count("getSignatureStatuses") >= 2


def test_rebroadcast_resends_identical_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(float(tick) for tick in range(0, 10_000, 3))
    monkeypatch.setattr(A.time, "monotonic", lambda: next(clock))
    chain = Chain(land_after=4)
    drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=None), chain)
    assert len(chain.sent) >= 2
    assert len(set(chain.sent)) == 1


def test_timeout_reports_an_unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(float(tick) for tick in range(10_000))
    monkeypatch.setattr(A.time, "monotonic", lambda: next(clock))
    chain = Chain(land_after=10**9)
    with pytest.raises(A.TransactionOutcomeUnknownError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=30), chain)
    assert "before sending again" in str(error.value)
    assert error.value.signature in str(error.value)
    assert error.value.last_valid_block_height == 150
    assert len(chain.sent) >= 1


def test_the_timeout_covers_preparation_and_nothing_is_sent_when_it_runs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter(float(tick) for tick in range(0, 10_000, 50))
    monkeypatch.setattr(A.time, "monotonic", lambda: next(clock))
    chain = Chain()
    with pytest.raises(RPCRequestError, match="Nothing was sent"):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=30), chain)
    assert chain.sent == []


def test_a_stale_blockhash_is_replaced_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter(float(tick) for tick in range(0, 10_000, 12))
    monkeypatch.setattr(A.time, "monotonic", lambda: next(clock))
    chain = Chain()
    drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=None), chain)
    methods = [method for method, _ in chain.calls]
    assert methods.count("getLatestBlockhash") == 2
    assert methods.index("sendTransaction") > len(methods) - 1 - methods[::-1].index(
        "getLatestBlockhash"
    )


def test_transient_polling_errors_do_not_abandon_a_sent_transaction() -> None:
    chain = Chain()
    failures = iter([True, True, False])

    def flaky(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses" and next(failures, False):
            raise httpx.ConnectError("connection reset")
        return chain(method, params)

    signature, _ = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), flaky)
    assert signature
    assert len(chain.sent) == 1


def test_a_lost_send_response_keeps_tracking_the_same_signature() -> None:
    # The node forwarded the transaction but the reply never arrived. The
    # caller must get the signature of the bytes that were sent, not a bare
    # timeout that invites a second payment.
    chain = Chain(land_after=2)
    lost = iter([True])

    def node(method: str, params: Any) -> Any:
        result = chain(method, params)
        if method == "sendTransaction" and next(lost, False):
            raise httpx.ReadTimeout("timed out")
        return result

    signature, _ = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert signature == b58encode_str(chain.sent[0][1:65])
    assert len(set(chain.sent)) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("reset"),
        RPCRequestError("Bad gateway", code=502),
        RPCRequestError("Internal error", code=-32603),
    ],
)
def test_an_ambiguous_send_failure_never_reports_that_nothing_was_sent(
    reply: Exception,
) -> None:
    chain = Chain(land_after=10**9, height=151)

    def node(method: str, params: Any) -> Any:
        result = chain(method, params)
        if method == "sendTransaction":
            raise reply
        return result

    with pytest.raises(A.TransactionExpiredError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert error.value.signature


def test_a_preflight_rejection_is_definite_and_stops_at_once() -> None:
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "sendTransaction":
            raise RPCRequestError(
                "Transaction simulation failed",
                code=-32002,
                data={"err": {"InstructionError": [0, "Custom"]}, "logs": ["x"]},
            )
        return chain(method, params)

    with pytest.raises(A.SimulationError):
        drive(
            A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, compute_unit_limit=None),
            node,
        )
    assert "getSignatureStatuses" not in [method for method, _ in chain.calls]


def test_a_failure_below_the_requested_commitment_is_not_final() -> None:
    # Failed on a fork at "processed", then succeeded on the canonical chain.
    statuses = iter(
        [
            {
                "err": {"InstructionError": [0, "Custom"]},
                "confirmationStatus": "processed",
            },
            None,
            {"err": None, "confirmationStatus": "confirmed"},
            {"err": None, "confirmationStatus": "finalized"},
        ]
    )
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            return {"value": [next(statuses)]}
        return chain(method, params)

    signature, _ = drive(
        A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, commitment="finalized"), node
    )
    assert signature


@pytest.mark.parametrize(
    "status",
    [{"slot": 123}, {"slot": 1, "err": None}, {"confirmationStatus": "finalized"}],
)
def test_an_incomplete_status_is_never_read_as_success(status: dict) -> None:
    chain = Chain(height=151)
    replies = iter([status, status])

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            return {"value": [next(replies, None)]}
        return chain(method, params)

    with pytest.raises(A.TransactionExpiredError):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)


def test_legacy_nodes_report_finality_as_null_confirmations() -> None:
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            return {"value": [{"slot": 5, "err": None, "confirmations": None}]}
        return chain(method, params)

    signature, _ = drive(
        A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, commitment="finalized"), node
    )
    assert signature


def test_success_found_by_the_expiry_recheck_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Alternating backends: first lookup says unknown, the height is past
    # expiry, the second lookup says finalized. That must return, not spin.
    # Time stands still while the transaction is prepared and leaps once sent.
    late = iter(1000.0 + tick for tick in range(10_000))
    sent: list[int] = []
    monkeypatch.setattr(A.time, "monotonic", lambda: next(late) if sent else 0.0)
    chain = Chain(height=151)
    replies = iter([None, {"err": None, "confirmationStatus": "finalized"}])

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            return {"value": [next(replies)]}
        if method == "sendTransaction":
            sent.append(1)
        return chain(method, params)

    signature, calls = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert signature
    assert [method for method, _ in calls].count("getSignatureStatuses") == 2


def test_instructions_are_snapshotted_before_the_first_request() -> None:
    other = PublicKey("2immgwYNHBbyVQKVGCEkgWpi53bLwWNRMB5G2nbgYV17")
    instruction = transfer(SENDER.public_key, RECIPIENT, 5)
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "simulateTransaction":
            # The caller mutates its own objects while the plan is waiting.
            instruction.keys[1] = AccountMeta(other, False, True)
            instruction.keys[0].is_writable = False
        return chain(method, params)

    drive(A.send_instructions_plan([instruction], [SENDER]), node)
    simulated = Transaction.from_buffer(chain.simulated[0]).instructions[-1]
    signed = Transaction.from_buffer(chain.sent[0]).instructions[-1]
    assert signed.keys[1].public_key == simulated.keys[1].public_key == RECIPIENT


def test_arguments_are_validated_before_any_request() -> None:
    bad: list[dict[str, Any]] = [
        {"timeout": -1},
        {"timeout": float("nan")},
        {"commitment": "final"},
        {"priority_fee": -5},
        {"compute_unit_limit": 1.5},
        {"poll_interval": 0},
    ]
    for kwargs in bad:
        chain = Chain()
        with pytest.raises(ValueError):
            drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, **kwargs), chain)
        assert chain.calls == [], kwargs


def test_sizing_simulation_does_not_charge_the_priority_price() -> None:
    # Fee = price x limit. Sizing runs at the maximum limit, so it must use a
    # zero price or a wallet that can afford the real fee would be refused.
    chain = Chain()
    _, calls = drive(
        A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, priority_fee=1_000_000), chain
    )
    draft = instructions_of(chain.simulated[0])
    assert (COMPUTE_BUDGET_PROGRAM_ID, b"\x03" + u64(0)) in draft
    final = instructions_of(chain.sent[0])
    assert (COMPUTE_BUDGET_PROGRAM_ID, b"\x03" + u64(1_000_000)) in final
    # The node then checks the real fee in preflight.
    send_config = next(p for m, p in calls if m == "sendTransaction")[1]
    assert send_config["skipPreflight"] is False


def test_on_signature_fires_before_the_transaction_is_sent() -> None:
    chain = Chain()
    seen: list[tuple[str, int]] = []
    signature, _ = drive(
        A.transfer_sol_plan(
            SENDER,
            RECIPIENT,
            sol=1,
            on_signature=lambda value: seen.append((value, len(chain.sent))),
        ),
        chain,
    )
    assert seen == [(signature, 0)]


def test_repeated_status_failures_keep_the_signature() -> None:
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            raise httpx.ConnectError("down")
        return chain(method, params)

    with pytest.raises(A.TransactionOutcomeUnknownError) as error:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert error.value.signature in str(error.value)


def test_exact_amounts_ignore_the_callers_decimal_context() -> None:
    import decimal

    with decimal.localcontext() as context:
        context.prec = 4
        balance = A.TokenBalance(
            MINT, RECIPIENT, RECIPIENT, 12_345_678, 6, TOKEN_PROGRAM_ID, True
        )
        assert str(balance.ui_amount) == "12.345678"
        value, _ = drive(
            A.sol_balance_plan(RECIPIENT), lambda m, p: {"value": 1_234_567_891}
        )
        assert str(value) == "1.234567891"


def test_already_processed_on_send_is_treated_as_sent() -> None:
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "sendTransaction":
            chain.sent.append(base64.b64decode(params[0]))
            raise RPCRequestError(
                "Transaction simulation failed: This transaction has already "
                "been processed",
                data={"err": "AlreadyProcessed"},
            )
        return chain(method, params)

    signature, _ = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert signature


def test_auto_priority_fee_uses_the_75th_percentile_with_a_cap() -> None:
    chain = Chain(fees=[0, 10, 20, 30, 40_000_000])
    drive(
        A.transfer_sol_plan(
            SENDER, RECIPIENT, sol=1, priority_fee="auto", max_priority_fee=25
        ),
        chain,
    )
    budget = [data for program, data in instructions_of(chain.sent[0])[:2]]
    assert budget[1] == b"\x03" + u64(25)  # 75th percentile is 30, capped at 25


def test_explicit_budget_and_no_simulation() -> None:
    chain = Chain()
    _, calls = drive(
        A.send_instructions_plan(
            [create_memo("x", [SENDER.public_key])],
            SENDER,
            compute_unit_limit=5_000,
            priority_fee=7,
        ),
        chain,
    )
    assert "simulateTransaction" not in [method for method, _ in calls]
    assert instructions_of(chain.sent[0])[:2] == [
        (COMPUTE_BUDGET_PROGRAM_ID, b"\x02" + u32(5_000)),
        (COMPUTE_BUDGET_PROGRAM_ID, b"\x03" + u64(7)),
    ]
    send_config = next(p for m, p in calls if m == "sendTransaction")[1]
    assert send_config["skipPreflight"] is False


def test_caller_supplied_compute_budget_is_respected_per_setting() -> None:
    # A caller-supplied unit limit turns off automatic sizing only: an
    # explicitly requested priority fee is still applied.
    chain = Chain(fees=[10, 20, 30])
    _, calls = drive(
        A.send_instructions_plan(
            [set_compute_unit_limit(9_999), create_memo("x", [SENDER.public_key])],
            [SENDER],
            priority_fee="auto",
        ),
        chain,
    )
    sent = instructions_of(chain.sent[0])
    assert [data[0] for program, data in sent if program == COMPUTE_BUDGET_PROGRAM_ID]
    assert sorted(
        data[0] for program, data in sent if program == COMPUTE_BUDGET_PROGRAM_ID
    ) == [2, 3]
    methods = [method for method, _ in calls]
    assert "getRecentPrioritizationFees" in methods
    assert "simulateTransaction" not in methods

    # A heap-frame request conflicts with nothing.
    chain = Chain()
    heap = Instruction([], COMPUTE_BUDGET_PROGRAM_ID, b"\x01" + u32(64 * 1024))
    _, calls = drive(
        A.send_instructions_plan(
            [heap, create_memo("x", [SENDER.public_key])], [SENDER], priority_fee=5
        ),
        chain,
    )
    tags = [
        data[0]
        for program, data in instructions_of(chain.sent[0])
        if program == COMPUTE_BUDGET_PROGRAM_ID
    ]
    assert sorted(tags) == [1, 2, 3]
    assert "simulateTransaction" in [method for method, _ in calls]


def test_conflicting_compute_budget_settings_are_refused() -> None:
    chain = Chain()
    with pytest.raises(ValueError, match="set it in one place only"):
        drive(
            A.send_instructions_plan(
                [set_compute_unit_limit(9_999), create_memo("x", [SENDER.public_key])],
                [SENDER],
                compute_unit_limit=5_000,
            ),
            chain,
        )
    assert chain.calls == []


def test_waiting_for_finalized_reads_confirmed_state() -> None:
    chain = Chain()

    def finalizing(method: str, params: Any) -> Any:
        result = chain(method, params)
        if method == "getSignatureStatuses":
            result["value"][0]["confirmationStatus"] = "finalized"
        return result

    _, calls = drive(
        A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, commitment="finalized"),
        finalizing,
    )
    by_method = dict(calls)
    assert by_method["getLatestBlockhash"] == [{"commitment": "confirmed"}]
    assert by_method["simulateTransaction"][1]["commitment"] == "confirmed"


def test_separate_fee_payer_signs_first() -> None:
    payer = Keypair.from_seed(bytes([7]) * 32)
    chain = Chain()
    drive(
        A.send_instructions_plan(
            [create_memo("x", [SENDER.public_key])], [SENDER], fee_payer=payer
        ),
        chain,
    )
    transaction = Transaction.from_buffer(chain.sent[0])
    assert transaction.fee_payer == payer.public_key
    assert transaction.verify_signatures()


def test_lookup_tables_produce_a_v0_transaction() -> None:
    from solathon.versioned import AddressLookupTableAccount

    table = AddressLookupTableAccount(
        PublicKey("2immgwYNHBbyVQKVGCEkgWpi53bLwWNRMB5G2nbgYV17"),
        [RECIPIENT, MINT],
    )
    chain = Chain()
    drive(
        A.send_instructions_plan(
            [create_memo("x", [SENDER.public_key])], [SENDER], lookup_tables=[table]
        ),
        chain,
    )
    transaction = VersionedTransaction.from_buffer(chain.sent[0])
    assert transaction.version == 0
    assert transaction.verify_signatures()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"sol": 1, "lamports": 1}, "exactly one of sol="),
        ({}, "exactly one of sol="),
        ({"sol": 0}, "greater than zero"),
        ({"lamports": -5}, "greater than zero"),
        ({"sol": "0.0000000001"}, "fractional lamports"),
    ],
)
def test_amount_units_cannot_be_confused(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, **kwargs), Chain())


def test_argument_errors_say_what_to_pass() -> None:
    with pytest.raises(ValueError, match="not a valid Solana address"):
        drive(A.transfer_sol_plan(SENDER, "nonsense", sol=1), Chain())
    with pytest.raises(TypeError, match="Keypair that can sign"):
        drive(A.transfer_sol_plan(SENDER.public_key, RECIPIENT, sol=1), Chain())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="nothing to send"):
        drive(A.send_instructions_plan([], [SENDER]), Chain())
    with pytest.raises(ValueError, match="'processed', 'confirmed' or 'finalized'"):
        drive(
            A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, commitment="final"),  # type: ignore[arg-type]
            Chain(),
        )


# --------------------------------------------------------------------------- #
# transfer_token and balances
# --------------------------------------------------------------------------- #


def mint_account(program_id: PublicKey, decimals: int = 6) -> dict[str, Any]:
    data = bytes(36) + u64(10**12) + bytes([decimals, 1]) + bytes(36)
    return {
        "owner": str(program_id),
        "data": [base64.b64encode(data).decode(), "base64"],
    }


def token_account(
    program_id: PublicKey, mint: PublicKey, owner: PublicKey, amount: int
) -> dict[str, Any]:
    data = bytes(mint) + bytes(owner) + u64(amount) + bytes(36) + b"\x01" + bytes(56)
    assert len(data) == 165
    return {
        "owner": str(program_id),
        "data": [base64.b64encode(data).decode(), "base64"],
    }


def system_account() -> dict[str, Any]:
    return {"owner": str(SYSTEM_PROGRAM_ID), "data": ["", "base64"]}


@pytest.mark.parametrize("program_id", [TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID])
def test_transfer_token_creates_the_recipient_account(program_id: PublicKey) -> None:
    source = get_associated_token_address(SENDER.public_key, MINT, program_id)
    destination = get_associated_token_address(RECIPIENT, MINT, program_id)
    chain = Chain(
        accounts={
            str(MINT): mint_account(program_id),
            str(RECIPIENT): system_account(),
            str(source): token_account(program_id, MINT, SENDER.public_key, 50_000_000),
        }
    )
    drive(A.transfer_token_plan(SENDER, RECIPIENT, MINT, amount="12.5"), chain)
    transaction = Transaction.from_buffer(chain.sent[0])
    limit, create, transfer = transaction.instructions
    assert create.program_id == ASSOCIATED_TOKEN_PROGRAM_ID
    assert bytes(create.data) == b"\x01"  # idempotent create
    assert transfer.program_id == program_id
    assert bytes(transfer.data) == b"\x0c" + u64(12_500_000) + b"\x06"
    assert [meta.public_key for meta in transfer.keys] == [
        source,
        MINT,
        destination,
        SENDER.public_key,
    ]


def test_transfer_token_skips_creation_when_the_account_exists() -> None:
    source = get_associated_token_address(SENDER.public_key, MINT)
    destination = get_associated_token_address(RECIPIENT, MINT)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_PROGRAM_ID),
            str(source): token_account(TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 10),
            str(destination): token_account(TOKEN_PROGRAM_ID, MINT, RECIPIENT, 0),
        }
    )
    drive(A.transfer_token_plan(SENDER, RECIPIENT, MINT, base_units=10), chain)
    sent = instructions_of(chain.sent[0])
    # Classic token accounts can change owner, so the idempotent create stays
    # in: the Associated Token Program re-checks owner and mint on chain.
    assert [program for program, _ in sent] == [
        COMPUTE_BUDGET_PROGRAM_ID,
        ASSOCIATED_TOKEN_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
    ]
    assert sent[1][1] == b"\x01"  # CreateIdempotent

    # The caller declined account creation: plain transfer only.
    chain = Chain(accounts=chain.accounts)
    drive(
        A.transfer_token_plan(
            SENDER, RECIPIENT, MINT, base_units=10, create_recipient_account=False
        ),
        chain,
    )
    programs = [program for program, _ in instructions_of(chain.sent[0])]
    assert programs == [COMPUTE_BUDGET_PROGRAM_ID, TOKEN_PROGRAM_ID]

    # Token-2022 associated accounts have an immutable owner: nothing to add.
    source22 = get_associated_token_address(
        SENDER.public_key, MINT, TOKEN_2022_PROGRAM_ID
    )
    destination22 = get_associated_token_address(RECIPIENT, MINT, TOKEN_2022_PROGRAM_ID)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_2022_PROGRAM_ID),
            str(source22): token_account(
                TOKEN_2022_PROGRAM_ID, MINT, SENDER.public_key, 10
            ),
            str(destination22): token_account(
                TOKEN_2022_PROGRAM_ID, MINT, RECIPIENT, 0
            ),
        }
    )
    drive(A.transfer_token_plan(SENDER, RECIPIENT, MINT, base_units=10), chain)
    programs = [program for program, _ in instructions_of(chain.sent[0])]
    assert programs == [COMPUTE_BUDGET_PROGRAM_ID, TOKEN_2022_PROGRAM_ID]


def test_transfer_token_accepts_a_token_account_as_recipient() -> None:
    source = get_associated_token_address(SENDER.public_key, MINT)
    other_owner = PublicKey("2immgwYNHBbyVQKVGCEkgWpi53bLwWNRMB5G2nbgYV17")
    existing = token_account(TOKEN_PROGRAM_ID, MINT, other_owner, 5)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_PROGRAM_ID),
            str(RECIPIENT): existing,
            str(source): token_account(TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 10),
        }
    )
    drive(A.transfer_token_plan(SENDER, RECIPIENT, MINT, base_units=1), chain)
    transfer = Transaction.from_buffer(chain.sent[0]).instructions[-1]
    assert transfer.keys[2].public_key == RECIPIENT


def test_transfer_token_refusals_happen_before_signing() -> None:
    source = get_associated_token_address(SENDER.public_key, MINT)
    wrong_mint = token_account(TOKEN_PROGRAM_ID, RECIPIENT, RECIPIENT, 5)
    cases: list[tuple[dict[str, Any], dict[str, Any], str]] = [
        ({}, {"amount": 1}, "does not exist on this cluster"),
        ({str(MINT): system_account()}, {"amount": 1}, "is not a token mint"),
        (
            {str(MINT): mint_account(TOKEN_PROGRAM_ID)},
            {"amount": 1},
            "no token account",
        ),
        (
            {
                str(MINT): mint_account(TOKEN_PROGRAM_ID),
                str(source): token_account(
                    TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 5
                ),
            },
            {"amount": "1"},
            "Insufficient token balance: the sender holds 0.000005",
        ),
        (
            {
                str(MINT): mint_account(TOKEN_PROGRAM_ID),
                str(source): token_account(
                    TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 5
                ),
            },
            {"base_units": 1, "create_recipient_account": False},
            "create_recipient_account=True",
        ),
        (
            {str(MINT): mint_account(TOKEN_PROGRAM_ID), str(RECIPIENT): wrong_mint},
            {"base_units": 1},
            "different mint",
        ),
        ({str(MINT): mint_account(TOKEN_PROGRAM_ID)}, {}, "exactly one of amount="),
        (
            {str(MINT): mint_account(TOKEN_PROGRAM_ID)},
            {"amount": "0.0000001"},
            "decimal places",
        ),
    ]
    for accounts, kwargs, message in cases:
        chain = Chain(accounts=accounts)
        with pytest.raises(ValueError, match=message):
            drive(A.transfer_token_plan(SENDER, RECIPIENT, MINT, **kwargs), chain)
        assert chain.sent == [] and chain.simulated == []


OTHER = PublicKey("2immgwYNHBbyVQKVGCEkgWpi53bLwWNRMB5G2nbgYV17")


def _refused(
    accounts: dict[str, Any], message: str, recipient: Any = RECIPIENT, **kw: Any
) -> None:
    source = get_associated_token_address(SENDER.public_key, MINT)
    accounts = {
        str(MINT): mint_account(TOKEN_PROGRAM_ID),
        str(source): token_account(TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 10),
        **accounts,
    }
    chain = Chain(accounts=accounts)
    with pytest.raises(ValueError, match=message):
        drive(A.transfer_token_plan(SENDER, recipient, MINT, base_units=1, **kw), chain)
    assert chain.sent == [] and chain.simulated == []


def test_a_token_account_of_the_other_token_program_is_not_treated_as_a_wallet() -> (
    None
):
    # Deriving an associated account "owned" by a token account would strand
    # the funds in a nested account.
    foreign = token_account(TOKEN_2022_PROGRAM_ID, MINT, OTHER, 5)
    _refused({str(RECIPIENT): foreign}, "other token program")


def test_a_mint_or_multisig_recipient_is_refused() -> None:
    _refused({str(RECIPIENT): mint_account(TOKEN_PROGRAM_ID)}, "not a token account")


def test_an_off_curve_recipient_needs_explicit_permission() -> None:
    # A not-yet-created associated token account address is off curve; so is
    # every program-derived address.
    unborn = get_associated_token_address(OTHER, MINT)
    assert not unborn.is_on_curve()
    _refused({}, "not a wallet address", recipient=unborn)

    source = get_associated_token_address(SENDER.public_key, MINT)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_PROGRAM_ID),
            str(source): token_account(TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 10),
        }
    )
    drive(
        A.transfer_token_plan(
            SENDER, unborn, MINT, base_units=1, allow_owner_off_curve=True
        ),
        chain,
    )
    transfer_ix = Transaction.from_buffer(chain.sent[0]).instructions[-1]
    assert transfer_ix.keys[2].public_key == get_associated_token_address(unborn, MINT)


def test_an_associated_account_reassigned_to_someone_else_is_refused() -> None:
    destination = get_associated_token_address(RECIPIENT, MINT)
    hijacked = token_account(TOKEN_PROGRAM_ID, MINT, OTHER, 0)
    _refused({str(destination): hijacked}, "Refusing to send")


def test_a_frozen_account_is_reported_before_signing() -> None:
    destination = get_associated_token_address(RECIPIENT, MINT)
    frozen = token_account(TOKEN_PROGRAM_ID, MINT, RECIPIENT, 0)
    raw = bytearray(base64.b64decode(frozen["data"][0]))
    raw[108] = 2
    frozen["data"][0] = base64.b64encode(bytes(raw)).decode()
    _refused({str(destination): frozen}, "is frozen")


def test_a_balance_ignores_an_associated_account_that_changed_hands() -> None:
    address = get_associated_token_address(RECIPIENT, MINT)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_PROGRAM_ID),
            str(address): token_account(TOKEN_PROGRAM_ID, MINT, OTHER, 77),
        }
    )
    balance, _ = drive(A.token_balance_plan(RECIPIENT, MINT), chain)
    assert balance.amount == 0 and balance.exists is False


def test_token_balance_reads_the_right_program_and_reports_missing_accounts() -> None:
    address = get_associated_token_address(RECIPIENT, MINT, TOKEN_2022_PROGRAM_ID)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_2022_PROGRAM_ID, decimals=9),
            str(address): token_account(
                TOKEN_2022_PROGRAM_ID, MINT, RECIPIENT, 1_500_000_000
            ),
        }
    )
    balance, _ = drive(A.token_balance_plan(RECIPIENT, MINT), chain)
    assert balance.amount == 1_500_000_000
    assert balance.ui_amount == Decimal("1.5")
    assert balance.ui_amount_string == "1.500000000"
    assert balance.token_account == address
    assert balance.program_id == TOKEN_2022_PROGRAM_ID
    assert balance.to_dict()["amount"] == "1500000000"

    empty, _ = drive(
        A.token_balance_plan(RECIPIENT, MINT),
        Chain(accounts={str(MINT): mint_account(TOKEN_PROGRAM_ID)}),
    )
    assert (empty.amount, empty.exists, empty.decimals) == (0, False, 6)


def test_token_balances_merges_both_programs_and_hides_empty_accounts() -> None:
    def entry(mint: PublicKey, amount: int) -> dict[str, Any]:
        return {
            "pubkey": str(get_associated_token_address(RECIPIENT, mint)),
            "account": {
                "data": {
                    "parsed": {
                        "info": {
                            "mint": str(mint),
                            "tokenAmount": {"amount": str(amount), "decimals": 6},
                        }
                    }
                }
            },
        }

    def node(method: str, params: Any) -> Any:
        assert method == "getTokenAccountsByOwner"
        if params[1]["programId"] == str(TOKEN_PROGRAM_ID):
            return {"value": [entry(MINT, 2_500_000), entry(SYSTEM_PROGRAM_ID, 0)]}
        return {"value": [entry(RECIPIENT, 1)]}

    balances, calls = drive(A.token_balances_plan(RECIPIENT), node)
    assert len(calls) == 2
    assert {str(b.mint): b.ui_amount_string for b in balances} == {
        str(MINT): "2.500000",
        str(RECIPIENT): "0.000001",
    }
    everything, _ = drive(A.token_balances_plan(RECIPIENT, include_zero=True), node)
    assert len(everything) == 3


def test_sol_balance_is_an_exact_decimal() -> None:
    balance, calls = drive(
        A.sol_balance_plan(RECIPIENT), lambda method, params: {"value": 1_234_567_891}
    )
    assert balance == Decimal("1.234567891")
    assert calls == [("getBalance", [str(RECIPIENT), {"commitment": "confirmed"}])]


def test_airdrop_waits_for_confirmation_and_explains_faucet_errors() -> None:
    chain = Chain(land_after=3)

    def faucet(method: str, params: Any) -> Any:
        if method == "requestAirdrop":
            assert params[:2] == [str(RECIPIENT), 2_000_000_000]
            return "airdrop-signature"
        return chain(method, params)

    signature, calls = drive(A.airdrop_plan(RECIPIENT, sol=2), faucet)
    assert signature == "airdrop-signature"
    assert [m for m, _ in calls].count("getSignatureStatuses") == 3

    def closed(method: str, params: Any) -> Any:
        raise RPCRequestError("429 Too Many Requests")

    with pytest.raises(RPCRequestError, match="faucet.solana.com"):
        drive(A.airdrop_plan(RECIPIENT, sol=2), closed)


# --------------------------------------------------------------------------- #
# Client wiring
# --------------------------------------------------------------------------- #

HELPERS = [
    "send_instructions",
    "transfer_sol",
    "transfer_token",
    "airdrop",
    "get_sol_balance",
    "get_token_balance",
    "get_token_balances",
]


@pytest.mark.parametrize("name", HELPERS)
def test_helpers_exist_on_both_clients_with_identical_signatures(name: str) -> None:
    sync_method = getattr(Client, name)
    async_method = getattr(AsyncClient, name)
    assert inspect.signature(sync_method) == inspect.signature(async_method)
    assert inspect.iscoroutinefunction(async_method)
    assert not inspect.iscoroutinefunction(sync_method)
    assert "Example:" in inspect.getdoc(sync_method)
    assert "await client." in inspect.getdoc(async_method)


def rpc_transport(chain: Chain) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        result = chain(body["method"], body["params"])
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
        )

    return httpx.MockTransport(handler)


@pytest.mark.parametrize("clean_response", [True, False])
def test_sync_and_async_clients_send_the_same_transaction(clean_response: bool) -> None:
    sync_chain, async_chain = Chain(), Chain()
    with Client(
        "http://rpc.test",
        clean_response=clean_response,
        http_client=httpx.Client(transport=rpc_transport(sync_chain)),
    ) as client:
        sync_signature = client.transfer_sol(SENDER, RECIPIENT, lamports=5)

    async def run() -> str:
        async with AsyncClient(
            "http://rpc.test",
            clean_response=clean_response,
            http_client=httpx.AsyncClient(transport=rpc_transport(async_chain)),
        ) as client:
            return await client.transfer_sol(SENDER, RECIPIENT, lamports=5)

    assert asyncio.run(run()) == sync_signature
    assert sync_chain.sent == async_chain.sent


@pytest.mark.parametrize("client_class", [Client, AsyncClient])
@pytest.mark.parametrize(
    "name", ["get_sol_balance", "get_token_balance", "get_token_balances"]
)
def test_balance_helpers_read_confirmed_state_by_default(
    client_class: type, name: str
) -> None:
    # The RPC default is finalized, which hides funds that arrived a moment
    # ago and makes "send, then check the balance" look broken.
    parameter = inspect.signature(getattr(client_class, name)).parameters["commitment"]
    assert parameter.default == "confirmed"


def test_an_overspend_names_the_shortfall_in_sol() -> None:
    error = A.SimulationError(
        {"InstructionError": [1, {"Custom": 1}]},
        [
            "Program 11111111111111111111111111111111 invoke [1]",
            "Transfer: insufficient lamports 2982613280, need 100000000000",
        ],
        150,
    )
    assert "needs 100 SOL but the sending account holds 2.98261328 SOL" in str(error)


def test_hints_match_the_exact_error_name() -> None:
    assert "fee payer has no SOL" in str(A.SimulationError("AccountNotFound", [], 0))
    # A different error that merely contains the same words gets no such hint.
    assert "fee payer" not in str(A.SimulationError("ProgramAccountNotFound", [], 0))
    nested = {"InstructionError": [2, "ComputationalBudgetExceeded"]}
    assert "compute units" in str(A.SimulationError(nested, [], 0))
    rent = {"InsufficientFundsForRent": {"account_index": 1}}
    assert "rent-exempt minimum" in str(A.SimulationError(rent, [], 0))


def test_mint_tokens_shares_the_amount_rules_and_can_carry_a_memo() -> None:
    chain = Chain(
        accounts={
            str(MINT): {
                **mint_account(TOKEN_PROGRAM_ID),
                "data": [
                    base64.b64encode(
                        b"\x01\x00\x00\x00"
                        + bytes(SENDER.public_key)
                        + u64(0)
                        + bytes([6, 1])
                        + bytes(36)
                    ).decode(),
                    "base64",
                ],
            },
            str(RECIPIENT): system_account(),
        }
    )
    drive(
        A.mint_tokens_plan(SENDER, MINT, RECIPIENT, amount="3", memo="batch 7"), chain
    )
    programs = [program for program, _ in instructions_of(chain.sent[0])]
    assert programs == [
        COMPUTE_BUDGET_PROGRAM_ID,
        ASSOCIATED_TOKEN_PROGRAM_ID,
        MEMO_PROGRAM_ID,
        TOKEN_PROGRAM_ID,
    ]
    mint_ix = instructions_of(chain.sent[0])[-1][1]
    assert mint_ix == b"\x0e" + u64(3_000_000) + b"\x06"

    stranger = Keypair()
    chain = Chain(accounts=chain.accounts)
    with pytest.raises(ValueError, match="not the mint authority"):
        drive(A.mint_tokens_plan(stranger, MINT, amount="3"), chain)
    assert chain.sent == []


# --------------------------------------------------------------------------- #
# Second review round
# --------------------------------------------------------------------------- #


def test_an_error_answering_a_resent_request_is_not_a_rejection() -> None:
    from solathon.core.http import ResentResponse

    # The first attempt may have been accepted before its reply was lost; the
    # HTTP layer resent it and a second node refused. That proves nothing.
    resent = RPCRequestError(
        "Node is unhealthy", code=-32005, response=ResentResponse({"error": {}})
    )
    assert not A._is_node_rejection(resent)
    assert A._is_node_rejection(RPCRequestError("Node is unhealthy", code=-32005))

    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "sendTransaction" and not chain.sent:
            chain(method, params)
            raise resent
        return chain(method, params)

    signature, _ = drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert signature == b58encode_str(chain.sent[0][1:65])


@pytest.mark.parametrize(
    ("code", "data", "definite"),
    [
        (-32002, {"err": "AccountNotFound"}, True),
        (-32003, None, True),
        (-32006, None, True),
        (-32013, None, True),
        (-32602, None, True),
        (-32603, None, False),  # internal error: the node may have forwarded it
        (-32603, {"err": "SomethingProviderSpecific"}, False),
        (-32099, {"err": "Throttled"}, False),
        (None, None, False),
    ],
)
def test_only_documented_refusals_count_as_rejection(
    code: int | None, data: Any, definite: bool
) -> None:
    error = RPCRequestError("refused", code=code, data=data)
    assert A._is_node_rejection(error) is definite


@pytest.mark.parametrize(
    "bad", [{"value": []}, {}, {"value": ["bad"]}, {"value": [None, None]}, None]
)
def test_malformed_status_replies_never_lead_to_expiry(bad: Any) -> None:
    # The height is past expiry, but "the node does not know the signature"
    # was never actually said.
    chain = Chain(height=151)

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            chain.calls.append((method, params))
            return bad
        return chain(method, params)

    with pytest.raises(A.TransactionOutcomeUnknownError, match="repeated RPC errors"):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert len(chain.sent) == 1


def test_an_unknown_confirmation_level_is_not_success() -> None:
    unknown = {"err": None, "confirmationStatus": "optimistic", "confirmations": None}
    assert not A._reached(unknown, "processed")
    # The old-node form is only used when confirmationStatus is absent.
    assert A._reached({"err": None, "confirmations": None}, "finalized")
    assert not A._reached({"err": None, "confirmations": 3}, "processed")


def test_a_node_that_never_answers_block_height_does_not_poll_forever() -> None:
    chain = Chain(land_after=10**9)

    def node(method: str, params: Any) -> Any:
        if method == "getBlockHeight":
            chain.calls.append((method, params))
            raise RPCRequestError("height unavailable", code=-32000)
        return chain(method, params)

    plan = A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=None)
    with pytest.raises(A.TransactionOutcomeUnknownError, match="repeated RPC errors"):
        drive(plan, node)
    assert [method for method, _ in chain.calls].count("getBlockHeight") == 6


def test_the_deadline_is_checked_after_a_slow_blockhash_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(A.time, "monotonic", lambda: now[0])
    chain = Chain()
    blockhash_requests = [0]

    def node(method: str, params: Any) -> Any:
        if method == "simulateTransaction":
            now[0] = 11.0  # Slow enough that the blockhash is refreshed.
        if method == "getLatestBlockhash":
            blockhash_requests[0] += 1
            if blockhash_requests[0] == 2:
                now[0] = 20.0  # The refresh itself outlasts the timeout.
        return chain(method, params)

    with pytest.raises(RPCRequestError, match="Nothing was sent"):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, timeout=12), node)
    assert chain.sent == [] and blockhash_requests == [2]


def test_a_slow_on_signature_callback_cannot_send_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(A.time, "monotonic", lambda: now[0])
    chain = Chain()

    def slow(_signature: str) -> None:
        now[0] = 500.0

    with pytest.raises(RPCRequestError, match="Nothing was sent"):
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1, on_signature=slow), chain)
    assert chain.sent == []


def test_token_helpers_time_their_own_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(A.time, "monotonic", lambda: now[0])
    source = get_associated_token_address(SENDER.public_key, MINT)
    chain = Chain(
        accounts={
            str(MINT): mint_account(TOKEN_PROGRAM_ID),
            str(source): token_account(TOKEN_PROGRAM_ID, MINT, SENDER.public_key, 10),
            str(RECIPIENT): system_account(),
        }
    )

    def node(method: str, params: Any) -> Any:
        if method == "getMultipleAccounts":
            now[0] += 40.0  # Two slow account reads use up the whole timeout.
        return chain(method, params)

    plan = A.transfer_token_plan(SENDER, RECIPIENT, MINT, base_units=10, timeout=60)
    with pytest.raises(RPCRequestError, match="Nothing was sent"):
        drive(plan, node)
    assert chain.sent == []


def test_a_price_set_by_the_caller_is_zeroed_only_in_the_sizing_simulation() -> None:
    chain = Chain()
    instructions = [
        set_compute_unit_price(5_000_000),
        transfer(SENDER.public_key, RECIPIENT, 7),
    ]
    _, calls = drive(A.send_instructions_plan(instructions, [SENDER]), chain)
    simulated = [data for _, data in instructions_of(chain.simulated[0])]
    sent = [data for _, data in instructions_of(chain.sent[0])]
    price = bytes(set_compute_unit_price(5_000_000).data)
    assert bytes(set_compute_unit_price(0).data) in simulated and price not in simulated
    assert price in sent
    # The final transaction carries a real fee, so the node checks it once more.
    send_config = next(
        params for method, params in calls if method == "sendTransaction"
    )
    assert send_config[1]["skipPreflight"] is False


def test_metadata_rent_follows_the_token_2022_padding_rule() -> None:
    from solathon.token import TokenExtensionType, get_mint_len

    chain = Chain()
    rent_sizes: list[int] = []

    def node(method: str, params: Any) -> Any:
        if method == "getMinimumBalanceForRentExemption":
            rent_sizes.append(params[0])
            return 5_000_000
        return chain(method, params)

    # 234 fixed bytes + 84 + 36 + 1 = 355, the size of a multisig account,
    # which Token-2022 pads so the two can never be confused.
    drive(A.create_token_plan(SENDER, decimals=6, name="N" * 36, symbol="S"), node)
    expected = get_mint_len(
        [TokenExtensionType.METADATA_POINTER], variable_len_bytes=84 + 37
    )
    assert rent_sizes == [expected] and expected != 355


def test_messages_do_not_depend_on_the_callers_decimal_context() -> None:
    from decimal import localcontext

    logs = ["Transfer: insufficient lamports 123456789, need 127777777"]
    with localcontext() as context:
        context.prec = 2
        message = str(A.SimulationError("custom", logs, 0))
    assert "needs 0.127777777 SOL" in message and "holds 0.123456789 SOL" in message


def test_unknown_outcome_messages_leave_out_the_rpc_url() -> None:
    request = httpx.Request("POST", "https://rpc.example.com/?api-key=SECRET")
    failure = httpx.HTTPStatusError(
        "Client error '401' for url 'https://rpc.example.com/?api-key=SECRET'",
        request=request,
        response=httpx.Response(401, request=request),
    )
    chain = Chain()

    def node(method: str, params: Any) -> Any:
        if method == "getSignatureStatuses":
            raise failure
        return chain(method, params)

    with pytest.raises(A.TransactionOutcomeUnknownError) as caught:
        drive(A.transfer_sol_plan(SENDER, RECIPIENT, sol=1), node)
    assert "HTTP 401" in str(caught.value) and "SECRET" not in str(caught.value)

    def faucet(method: str, params: Any) -> Any:
        raise failure

    with pytest.raises(RPCRequestError) as caught:
        drive(A.airdrop_plan(RECIPIENT, sol=1), faucet)
    assert "HTTP 401" in str(caught.value) and "SECRET" not in str(caught.value)
