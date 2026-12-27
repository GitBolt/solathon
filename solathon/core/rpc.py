from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import httpx

from ..utils import RPCRequestError, validate_commitment
from .http import (
    _RETRYABLE_STATUS_CODES,
    ResentResponse,
    RPCDecodeError,
    _never_sent,
    _retry_delay,
)
from .types import BlockHash, Commitment, SignatureStatus

_COMMITMENT_RANK: dict[Commitment, int] = {
    "processed": 0,
    "confirmed": 1,
    "finalized": 2,
}

DEFAULT_BLOCKHASH = "11111111111111111111111111111111"

# Consecutive network failures tolerated while waiting for a confirmation.
_MAX_POLL_FAILURES = 5
# Agave rejects request bodies above 50 KiB.
_MAX_BATCH_BYTES = 45_000
_METHOD_NOT_FOUND = -32601
# JSON-RPC errors that prove a node refused a transaction it was sent once.
DEFINITE_REJECTION_CODES = frozenset(
    {
        -32002,  # Preflight failure
        -32003,  # Signature verification failure
        -32005,  # Node unhealthy
        -32006,  # Precompile verification failure
        -32013,  # Signature length mismatch
        -32600,  # Invalid request
        -32601,  # Method not found
        -32602,  # Invalid params
    }
)
_ACCOUNT_SCAN_METHODS = frozenset(
    {
        "getLargestAccounts",
        "getProgramAccounts",
        "getSupply",
        "getTokenAccountsByDelegate",
        "getTokenAccountsByOwner",
        "getTokenLargestAccounts",
    }
)


class RPCResponseError(RPCRequestError):
    """RPC failure retaining the original error object and response envelope."""

    def __init__(
        self,
        message: str,
        *,
        response: Any,
        error: Any = None,
        code: int | None = None,
        data: Any = None,
    ):
        super().__init__(
            message,
            code=code,
            data=data,
            response=response,
            error=error,
        )


class TransactionStatusError(RPCRequestError):
    """A submitted transaction failed, expired or could not be confirmed.

    ``signature`` identifies the transaction, so its status can be checked
    before anything is sent again.
    """

    def __init__(self, message: str, signature: str, **details: Any) -> None:
        super().__init__(message, **details)
        self.signature = signature


class _MalformedStatusError(RPCRequestError):
    """A getSignatureStatuses reply that says nothing about the transaction."""


def unwrap_rpc_envelope(response: Any) -> Any:
    """Unwrap a JSON-RPC result while retaining the exact failing envelope."""
    if not isinstance(response, dict):
        raise RPCResponseError(
            "RPC response was not a JSON object",
            response=response,
            data=response,
        )
    rpc_error = response.get("error")
    if rpc_error and not isinstance(rpc_error, dict):
        raise RPCResponseError(
            f"RPC Error: {rpc_error}", response=response, error=rpc_error
        )
    if rpc_error:
        raise RPCResponseError(
            f"RPC Error {rpc_error.get('code')}: {rpc_error.get('message')}",
            response=response,
            error=rpc_error,
            code=rpc_error.get("code"),
            data=rpc_error.get("data"),
        )
    if "result" not in response:
        raise RPCResponseError(
            "RPC response did not include a result", response=response
        )
    return response["result"]


def unwrap_method_result(method: str, response: Any) -> Any:
    """Unwrap a result, explaining methods that Agave 5.0 no longer serves."""
    try:
        return unwrap_rpc_envelope(response)
    except RPCResponseError as error:
        if error.code == _METHOD_NOT_FOUND and method in _ACCOUNT_SCAN_METHODS:
            error.add_note(
                f"{method} was removed in Agave 5.0. Use an RPC provider that "
                "indexes accounts, or fetch known addresses with "
                "get_multiple_accounts."
            )
        raise


def order_batch_responses(batch: list[dict[str, Any]], responses: Any) -> list[Any]:
    """Match batch responses to their requests, rejecting incomplete batches."""
    if not isinstance(responses, list):
        unwrap_rpc_envelope(responses)  # Raises when the whole batch was refused.
        raise RPCResponseError(
            "RPC batch response was not a JSON array", response=responses
        )
    by_id = {item.get("id"): item for item in responses if isinstance(item, dict)}
    if any(request["id"] not in by_id for request in batch):
        if None in by_id:
            unwrap_rpc_envelope(by_id[None])
        raise RPCResponseError(
            "RPC batch response is missing results", response=responses
        )
    return [by_id[request["id"]] for request in batch]


def accounts_requests_per_batch(chunk_size: int) -> int:
    """How many getMultipleAccounts calls fit in one request body."""
    return max(1, _MAX_BATCH_BYTES // (250 + 47 * chunk_size))


def needs_blockhash(transaction: Any) -> bool:
    """Whether a legacy transaction has no blockhash or nonce yet."""
    from ..transaction import Transaction

    return (
        isinstance(transaction, Transaction)
        and transaction.nonce_info is None
        and transaction.recent_blockhash is None
    )


def advances_nonce(transaction: Any) -> bool:
    """Whether the first instruction is the System AdvanceNonceAccount."""
    from .layouts import SYSTEM_PROGRAM_ID, InstructionType

    message = getattr(transaction, "message", None)
    instructions = getattr(message or transaction, "instructions", None)
    if not instructions:
        return False
    first = instructions[0]
    program_id = (
        message.account_keys[first.program_id_index]
        if message is not None
        else first.program_id
    )
    nonce_data = int(InstructionType.ADVANCE_NONCE_ACCOUNT).to_bytes(4, "little")
    # The runtime ignores trailing instruction data.
    return program_id == SYSTEM_PROGRAM_ID and bytes(first.data[:4]) == nonce_data


def confirmation_reached(
    signature: str, status: dict[str, Any] | None, commitment: Commitment
) -> bool:
    """Check a signature status, raising if the transaction failed on-chain.

    A failure below ``commitment`` is provisional, because its fork can still be
    dropped and the same transaction can succeed on another one.
    """
    if status is None:
        return False
    _validate_status(status)
    if not commitment_reached(status, commitment):
        return False
    if status["err"] is not None:
        raise TransactionStatusError(
            f"Transaction {signature} failed", signature, data=status["err"]
        )
    return True


def expired_error(
    signature: str, block_height: int, last_valid_block_height: int
) -> TransactionStatusError:
    return TransactionStatusError(
        f"Transaction {signature} expired before confirmation: its blockhash is no "
        "longer valid and this node has no record of the signature. It may still "
        "have landed, so check the signature before paying again.",
        signature,
        data={
            "blockHeight": block_height,
            "lastValidBlockHeight": last_valid_block_height,
        },
    )


def timeout_error(signature: str) -> TransactionStatusError:
    return TransactionStatusError(
        f"Transaction {signature} was not confirmed before timeout. It may still "
        "land, so check the signature before sending again.",
        signature,
    )


def unknown_outcome_error(signature: str, error: Exception) -> TransactionStatusError:
    """Wrap an error that stopped the tracking of a submitted transaction."""
    return TransactionStatusError(
        f"The outcome of transaction {signature} is unknown: {error}. Check the "
        "signature before sending again.",
        signature,
        code=getattr(error, "code", None),
        data=getattr(error, "data", None),
        response=getattr(error, "response", None),
        error=getattr(error, "error", None),
    )


def is_definite_rejection(error: BaseException) -> bool:
    """Whether a failed ``sendTransaction`` proves the node did not accept it.

    Any other failure leaves the outcome open, so the signature must still be
    tracked. That includes every reply to a resent request, because an earlier
    attempt may have been accepted.
    """
    if not isinstance(error, RPCRequestError) or isinstance(
        # A TransactionStatusError concerns a transaction that was submitted.
        error,
        (RPCDecodeError, TransactionStatusError),
    ):
        return False
    if isinstance(error.response, ResentResponse):
        return False
    if isinstance(error.data, dict) and error.data.get("err") == "AlreadyProcessed":
        return False  # The cluster already has these bytes.
    return isinstance(error.code, int) and error.code in DEFINITE_REJECTION_CODES


def submission_outcome_unknown(error: Exception, max_retries: int) -> bool:
    """Whether a transaction may have been submitted although sending raised."""
    if isinstance(error, RPCRequestError):
        return not is_definite_rejection(error)
    if not isinstance(error, httpx.HTTPError):
        return False
    if max_retries:
        return True  # An earlier attempt may have been accepted.
    if isinstance(error, httpx.HTTPStatusError):
        status_code = error.response.status_code
        return status_code >= 500 or status_code in (408, 425, 429)
    return not _never_sent(error)


def check_returned_signature(expected: str, returned: str) -> None:
    """Reject a node that acknowledged a different transaction."""
    if returned != expected:
        raise TransactionStatusError(
            f"The RPC node returned signature {returned} for transaction {expected}. "
            f"The outcome of {expected} is unknown, so check it before sending again.",
            expected,
            data={"expected": expected, "returned": returned},
        )


def poll_failure_delay(
    signature: str, error: Exception, failures: int, poll_interval: float
) -> float:
    """Return the back-off after a transient polling error, or re-raise it."""
    response = None
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        transient = response.status_code in _RETRYABLE_STATUS_CODES
    else:
        transient = isinstance(
            error, (httpx.TransportError, RPCDecodeError, _MalformedStatusError)
        )
    if not transient or failures >= _MAX_POLL_FAILURES:
        if isinstance(error, (httpx.HTTPError, RPCDecodeError, _MalformedStatusError)):
            error.add_note(
                f"Confirmation of transaction {signature} is unknown. Check its "
                "status before sending again."
            )
        raise error
    return _retry_delay(failures - 1, poll_interval, response)


def signature_status_payload(
    response: Any, clean_response: bool
) -> dict[str, Any] | None:
    """Return the raw status of the one signature asked about.

    None means the node has no record of it, which can lead to an expiry, so only
    an explicit null counts. Any other shape raises, and the caller polls again.
    """
    statuses = response
    if not clean_response:
        result = unwrap_rpc_envelope(response)
        statuses = result.get("value") if isinstance(result, dict) else None
    if not isinstance(statuses, list) or len(statuses) != 1:
        raise _MalformedStatusError("RPC returned an invalid signature status response")
    status = statuses[0]
    if status is None:
        return None
    if isinstance(status, SignatureStatus):
        status = status.raw
    _validate_status(status)
    return cast(dict[str, Any], status)


def _validate_status(status: Any) -> None:
    """Require the fields that decide the outcome of a transaction."""
    if (
        not isinstance(status, dict)
        or "err" not in status
        or status_commitment(status) is None
    ):
        raise _MalformedStatusError("RPC returned an invalid signature status entry")


@contextmanager
def malformed_status_guard() -> Iterator[None]:
    """Report a reply that the typed status models cannot parse as malformed."""
    try:
        yield
    except (KeyError, TypeError) as error:
        raise _MalformedStatusError(
            "RPC returned an invalid signature status response"
        ) from error


def block_height_value(response: Any, clean_response: bool) -> int:
    result = response if clean_response else unwrap_rpc_envelope(response)
    if isinstance(result, bool) or not isinstance(result, int):
        raise RPCRequestError("RPC returned an invalid block height")
    return result


def latest_blockhash_value(
    response: Any, clean_response: bool
) -> tuple[str, int | None]:
    result = response if clean_response else unwrap_rpc_envelope(response)
    if isinstance(result, BlockHash):
        return result.blockhash, result.last_valid_block_height
    if isinstance(result, dict) and "value" in result:
        result = result["value"]
    if not isinstance(result, dict) or not isinstance(result.get("blockhash"), str):
        raise RPCRequestError("RPC returned an invalid latest blockhash response")
    last_valid_block_height = result.get("lastValidBlockHeight")
    if last_valid_block_height is not None and (
        isinstance(last_valid_block_height, bool)
        or not isinstance(last_valid_block_height, int)
    ):
        raise RPCRequestError("RPC returned an invalid last valid block height")
    return result["blockhash"], last_valid_block_height


def transaction_signature_value(response: Any, clean_response: bool) -> str:
    result = response if clean_response else unwrap_rpc_envelope(response)
    if not isinstance(result, str):
        raise RPCRequestError("RPC returned an invalid transaction signature")
    return result


def response_context_slot(response: Any, clean_response: bool) -> int | None:
    if clean_response:
        context = getattr(response, "context", None)
    else:
        result = unwrap_rpc_envelope(response)
        context = result.get("context") if isinstance(result, dict) else None
    if not isinstance(context, dict):
        return None
    slot = context.get("slot")
    if slot is None:
        return None
    if isinstance(slot, bool) or not isinstance(slot, int):
        raise RPCRequestError("RPC returned an invalid context slot")
    return slot


def token_program_ids() -> tuple[str, str]:
    """Load SPL program IDs lazily to keep RPC-client imports dependency-light."""
    from ..token import TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID

    return str(TOKEN_PROGRAM_ID), str(TOKEN_2022_PROGRAM_ID)


def status_commitment(status: dict[str, Any]) -> Commitment | None:
    """Return the commitment a status reports, or None if it reports none."""
    reported = status.get("confirmationStatus")
    if isinstance(reported, str) and reported in _COMMITMENT_RANK:
        return cast(Commitment, reported)
    # Only nodes that report no confirmationStatus need the older field.
    if reported is not None or "confirmations" not in status:
        return None
    confirmations = status["confirmations"]
    if confirmations is None:
        return "finalized"  # An explicit null means the block is rooted.
    if isinstance(confirmations, bool) or not isinstance(confirmations, int):
        return None
    return "confirmed" if confirmations > 0 else "processed"


def commitment_reached(status: dict[str, Any], commitment: Commitment) -> bool:
    """Whether a status explicitly reports at least ``commitment``."""
    reported = status_commitment(status)
    if reported is None:
        return False
    return _COMMITMENT_RANK[reported] >= _COMMITMENT_RANK[commitment]


def has_landed(status: dict[str, Any] | None) -> bool:
    """Whether a status shows the transaction in a block at any commitment."""
    return status is not None and status_commitment(status) is not None


def validate_confirmation_polling(
    timeout: float | None,
    poll_interval: float,
    last_valid_block_height: int | None = None,
) -> None:
    if timeout is not None and (math.isnan(timeout) or timeout < 0):
        raise ValueError("timeout cannot be negative or NaN")
    if not math.isfinite(poll_interval) or poll_interval < 0:
        raise ValueError("poll_interval cannot be negative and must be finite")
    if last_valid_block_height is not None and (
        isinstance(last_valid_block_height, bool)
        or not isinstance(last_valid_block_height, int)
        or last_valid_block_height < 0
    ):
        raise ValueError("last_valid_block_height must be a non-negative integer")


def validate_raw_options(options: dict[str, Any] | None) -> None:
    if (options or {}).get("encoding", "base64") != "base64":
        raise ValueError("Raw transaction bytes require base64 encoding")


def validate_send_and_confirm(
    transaction: Any,
    options: dict[str, Any] | None,
    commitment: Commitment,
    last_valid_block_height: int | None,
    timeout: float | None,
    poll_interval: float,
) -> None:
    """Reject bad arguments before any request, so nothing can have been sent."""
    validate_commitment(commitment)
    validate_confirmation_polling(timeout, poll_interval, last_valid_block_height)
    validate_raw_options(options)
    if needs_blockhash(transaction):
        if last_valid_block_height is not None:
            raise ValueError(
                "last_valid_block_height only applies to a transaction that already "
                "has its matching recent blockhash"
            )
        return
    uses_nonce = getattr(transaction, "nonce_info", None) is not None or advances_nonce(
        transaction
    )
    if not uses_nonce:
        if last_valid_block_height is None:
            raise ValueError(
                "last_valid_block_height is required when the transaction "
                "already has a recent blockhash"
            )
        return
    if last_valid_block_height is not None:
        raise ValueError(
            "last_valid_block_height does not apply to durable-nonce transactions, "
            "which start with AdvanceNonceAccount and do not expire by block height"
        )
    if timeout is None or math.isinf(timeout):
        raise ValueError("A finite timeout is required for durable-nonce transactions")
