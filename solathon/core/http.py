from __future__ import annotations

import asyncio
import base64
import json
import random
import sys
import time
from collections.abc import Mapping
from typing import Any, cast

import httpx

from .. import __version__
from ..publickey import PublicKey
from .types import RPCResponse

_PRIMITIVE_TYPES = (str, int, float, bool)
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_DEFAULT_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)


def _encode_param(value: Any) -> Any:
    if value is None or type(value) in _PRIMITIVE_TYPES:
        return value
    if isinstance(value, PublicKey):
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
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                pass
    delay = base_backoff * (2**attempt)
    return delay + random.uniform(0.0, delay * 0.25)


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
    __slots__ = ("request_id",)

    def __init__(self) -> None:
        self.request_id = 0

    def build_data(
        self,
        method: str,
        params: list[Any] | None = None,
    ) -> dict[str, Any]:
        if not method:
            raise ValueError("RPC method cannot be empty")

        self.request_id += 1
        return {
            "jsonrpc": "2.0",
            "id": self.request_id,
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
        while True:
            try:
                response = self.client.post(
                    url=self.endpoint,
                    headers=self.headers,
                    content=body,
                )
            except httpx.TransportError:
                if attempt >= self.max_retries:
                    raise
                time.sleep(_retry_delay(attempt, self.retry_backoff))
                attempt += 1
                continue

            if (
                response.status_code in _RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                time.sleep(_retry_delay(attempt, self.retry_backoff, response))
                attempt += 1
                continue

            response.raise_for_status()
            return response.json()

    def send(self, data: dict[str, Any]) -> RPCResponse:
        return cast(RPCResponse[Any], self._post(data))

    def send_batch(self, batch: list[dict[str, Any]]) -> list[RPCResponse]:
        if not batch:
            return []
        return cast(list[RPCResponse[Any]], self._post(batch))

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def refresh(self) -> None:
        if self._owns_client:
            self.close()
            self.client = self._new_client()
        self.reset()

    def __enter__(self) -> HTTPClient:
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
        while True:
            try:
                response = await self.client.post(
                    url=self.endpoint,
                    headers=self.headers,
                    content=body,
                )
            except httpx.TransportError:
                if attempt >= self.max_retries:
                    raise
                await asyncio.sleep(_retry_delay(attempt, self.retry_backoff))
                attempt += 1
                continue

            if (
                response.status_code in _RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                await asyncio.sleep(_retry_delay(attempt, self.retry_backoff, response))
                attempt += 1
                continue

            response.raise_for_status()
            return response.json()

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

    async def refresh(self) -> None:
        if self._owns_client:
            await self.close()
            self.client = self._new_client()
        self.reset()

    async def __aenter__(self) -> AsyncHTTPClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
