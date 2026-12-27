from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, cast

import httpx

from .. import __version__
from ..publickey import PublicKey
from ..signature import Signature
from ..utils import RPCRequestError
from .types import RPCResponse

_PRIMITIVE_TYPES = (str, int, float, bool)
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
# A blockhash only lasts about 30 seconds, so longer waits are pointless.
_MAX_RETRY_DELAY = 30.0
# The faucet builds a new transaction per call, so a replay can pay out twice.
_NON_REPLAYABLE_METHODS = frozenset({"requestAirdrop"})
_DEFAULT_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)


def _encode_param(value: Any) -> Any:
    if value is None or type(value) in _PRIMITIVE_TYPES:
        return value
    if isinstance(value, (PublicKey, Signature)):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, list):
        return [_encode_param(item) for item in value]
    if isinstance(value, tuple):
        return [_encode_param(item) for item in value]
    if isinstance(value, dict):
        return {key: _encode_param(item) for key, item in value.items()}
    return value


def _dumps_compact(payload: Any) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _retry_delay(
    attempt: int,
    base_backoff: float,
    response: httpx.Response | None = None,
) -> float:
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            seconds = _parse_retry_after(retry_after)
            if seconds is not None:
                return min(seconds, _MAX_RETRY_DELAY)
    delay = base_backoff * (2 ** min(attempt, 32))
    return min(delay + random.uniform(0.0, delay * 0.25), _MAX_RETRY_DELAY)


def _parse_retry_after(value: str) -> float | None:
    """Parse the delta-seconds or HTTP-date form of a Retry-After header."""
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    if math.isnan(seconds):
        return None
    return max(0.0, seconds)


def _is_replayable(payload: Any) -> bool:
    requests = payload if isinstance(payload, list) else [payload]
    return all(item.get("method") not in _NON_REPLAYABLE_METHODS for item in requests)


def _never_sent(error: Exception) -> bool:
    """Whether the request certainly did not reach the server."""
    return isinstance(
        error,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.UnsupportedProtocol,
        ),
    )


def _should_retry_error(error: httpx.TransportError, payload: Any) -> bool:
    if isinstance(error, httpx.UnsupportedProtocol):
        return False
    return _never_sent(error) or _is_replayable(payload)


def _should_retry_status(status_code: int, payload: Any) -> bool:
    # Even a 429 can come from a gateway that already forwarded the request.
    return status_code in _RETRYABLE_STATUS_CODES and _is_replayable(payload)


class ResentResponse(dict[str, Any]):
    """A response to a request whose earlier attempt may also have been served."""


class RPCDecodeError(RPCRequestError, ValueError):
    """The endpoint answered with a body that is not JSON."""


def _decode_response(response: httpx.Response, payload: Any, resent: bool) -> Any:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        if response.text:
            error.add_note(f"Response body: {response.text[:500]}")
        raise
    try:
        result = response.json()
    except ValueError as error:
        raise RPCDecodeError(
            f"RPC endpoint returned a non-JSON response: {response.text[:200]!r}",
            code=response.status_code,
            data=response.text,
        ) from error
    if resent and isinstance(result, dict):
        return ResentResponse(_accept_resent_transaction(payload, result))
    return result


def _accept_resent_transaction(payload: Any, result: Any) -> Any:
    """Treat AlreadyProcessed as success when this client resent the transaction.

    A retried ``sendTransaction`` fails preflight if the first attempt landed
    but its response was lost, which would otherwise hide a sent transaction.
    """
    if (
        not isinstance(payload, dict)
        or payload.get("method") != "sendTransaction"
        or not isinstance(result, dict)
        or not isinstance(result.get("error"), dict)
    ):
        return result
    data = result["error"].get("data")
    if not isinstance(data, dict) or data.get("err") != "AlreadyProcessed":
        return result
    signature = first_signature(base64.b64decode(payload["params"][0]))
    return {"jsonrpc": "2.0", "id": result.get("id"), "result": signature}


def first_signature(wire: bytes) -> str:
    # v1 is marked 0x81, then the signer count, and ends with the signatures.
    # Legacy and v0 start with a one-byte signature count.
    start = len(wire) - 64 * wire[1] if wire[0] == 0x81 else 1
    return str(Signature(wire[start : start + 64]))


def _request_headers() -> dict[str, str]:
    version = sys.version_info
    return {
        "Content-Type": "application/json",
        "User-Agent": (
            "Solathon (https://github.com/GitBolt/solathon "
            f"{__version__}) Python{version[0]}.{version[1]}"
        ),
    }


class RequestBuilder:
    __slots__ = ("request_id", "_id_lock")

    def __init__(self) -> None:
        self.request_id = 0
        self._id_lock = threading.Lock()

    def build_data(
        self,
        method: str,
        params: list[Any] | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not method:
            raise ValueError("RPC method cannot be empty")

        with self._id_lock:
            self.request_id += 1
            request_id = self.request_id
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": _encode_param(
                [] if params is None or params == [None] else params
            ),
        }

    def reset(self) -> None:
        self.request_id = 0


class HTTPClient(RequestBuilder):
    """High-performance synchronous HTTP transport for Solana JSON-RPC.

    Features persistent connection pooling, compact JSON encoding, optional
    HTTP/2 multiplexing (``pip install "solathon[http2]"``), and configurable
    automatic retry with exponential backoff on 429/5xx/transport errors.
    """

    def __init__(
        self,
        endpoint: str,
        timeout: float = 30.0,
        *,
        client: httpx.Client | None = None,
        headers: Mapping[str, str] | None = None,
        http2: bool = False,
        max_retries: int = 0,
        retry_backoff: float = 0.25,
    ):
        super().__init__()
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if retry_backoff < 0:
            raise ValueError("retry_backoff cannot be negative")
        self.endpoint = endpoint
        self.timeout = timeout
        self.http2 = http2
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.headers = {**_request_headers(), **dict(headers or {})}
        self._owns_client = client is None
        self.client = client or self._new_client()

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.timeout,
            limits=_DEFAULT_LIMITS,
            http2=self.http2,
        )

    def _post(self, payload: Any) -> Any:
        body = _dumps_compact(payload)
        attempt = 0
        resent = False
        while True:
            try:
                response = self.client.post(
                    url=self.endpoint,
                    headers=self.headers,
                    content=body,
                )
            except httpx.TransportError as error:
                if attempt >= self.max_retries or not _should_retry_error(
                    error, payload
                ):
                    raise
                resent = resent or not _never_sent(error)
                time.sleep(_retry_delay(attempt, self.retry_backoff))
                attempt += 1
                continue

            if attempt < self.max_retries and _should_retry_status(
                response.status_code, payload
            ):
                resent = True
                time.sleep(_retry_delay(attempt, self.retry_backoff, response))
                attempt += 1
                continue

            return _decode_response(response, payload, resent)

    def send(self, data: dict[str, Any]) -> RPCResponse:
        return cast(RPCResponse[Any], self._post(data))

    def send_batch(self, batch: list[dict[str, Any]]) -> list[RPCResponse]:
        if not batch:
            return []
        return cast(list[RPCResponse[Any]], self._post(batch))

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _ensure_open(self) -> None:
        if self._owns_client and self.client.is_closed:
            self.client = self._new_client()

    def refresh(self) -> None:
        if self._owns_client:
            self.close()
            self.client = self._new_client()
        self.reset()

    def __enter__(self) -> HTTPClient:
        self._ensure_open()
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class AsyncHTTPClient(RequestBuilder):
    """High-performance asynchronous HTTP transport for Solana JSON-RPC."""

    def __init__(
        self,
        endpoint: str,
        timeout: float = 30.0,
        *,
        client: httpx.AsyncClient | None = None,
        headers: Mapping[str, str] | None = None,
        http2: bool = False,
        max_retries: int = 0,
        retry_backoff: float = 0.25,
    ):
        super().__init__()
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if retry_backoff < 0:
            raise ValueError("retry_backoff cannot be negative")
        self.endpoint = endpoint
        self.timeout = timeout
        self.http2 = http2
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.headers = {**_request_headers(), **dict(headers or {})}
        self._owns_client = client is None
        self.client = client or self._new_client()

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout,
            limits=_DEFAULT_LIMITS,
            http2=self.http2,
        )

    async def _post(self, payload: Any) -> Any:
        body = _dumps_compact(payload)
        attempt = 0
        resent = False
        while True:
            try:
                response = await self.client.post(
                    url=self.endpoint,
                    headers=self.headers,
                    content=body,
                )
            except httpx.TransportError as error:
                if attempt >= self.max_retries or not _should_retry_error(
                    error, payload
                ):
                    raise
                resent = resent or not _never_sent(error)
                await asyncio.sleep(_retry_delay(attempt, self.retry_backoff))
                attempt += 1
                continue

            if attempt < self.max_retries and _should_retry_status(
                response.status_code, payload
            ):
                resent = True
                await asyncio.sleep(_retry_delay(attempt, self.retry_backoff, response))
                attempt += 1
                continue

            return _decode_response(response, payload, resent)

    async def send(self, data: dict[str, Any]) -> RPCResponse:
        return cast(RPCResponse[Any], await self._post(data))

    async def send_batch(
        self,
        batch: list[dict[str, Any]],
    ) -> list[RPCResponse]:
        if not batch:
            return []
        return cast(list[RPCResponse[Any]], await self._post(batch))

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _ensure_open(self) -> None:
        if self._owns_client and self.client.is_closed:
            self.client = self._new_client()

    async def refresh(self) -> None:
        if self._owns_client:
            await self.close()
            self.client = self._new_client()
        self.reset()

    async def __aenter__(self) -> AsyncHTTPClient:
        self._ensure_open()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
