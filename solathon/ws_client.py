"""High-performance multiplexed pure-Python Solana WebSocket PubSub client.

Supports all Solana JSON-RPC WebSocket subscription methods over a single
shared connection with concurrent per-subscription async queues, automatic
unsubscribe on context-manager exit, and instant signature confirmation.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import websockets
from websockets.asyncio.client import ClientConnection

from .core.http import _encode_param
from .core.types import Commitment
from .publickey import PublicKey, PublicKeyLike
from .utils import RPCRequestError, validate_commitment


def normalize_ws_endpoint(endpoint: str) -> str:
    """Convert an HTTP(S) or WS(S) Solana RPC URL into a WebSocket URL.

    Local ``solana-test-validator`` URLs on port 8899 automatically map to
    the default PubSub port 8900.
    """
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("WebSocket endpoint must be a non-empty URL string")
    parsed = urlsplit(endpoint)
    scheme = parsed.scheme.lower()
    if scheme in ("ws", "wss"):
        return endpoint
    if scheme not in ("http", "https"):
        raise ValueError(
            "Invalid WebSocket endpoint. Must use ws://, wss://, http://, or https://"
        )
    ws_scheme = "wss" if scheme == "https" else "ws"
    netloc = parsed.netloc
    if parsed.port == 8899 and parsed.hostname in ("localhost", "127.0.0.1", "0.0.0.0"):
        netloc = f"{parsed.hostname}:8900"
    return urlunsplit((ws_scheme, netloc, parsed.path, parsed.query, parsed.fragment))


class Subscription:
    """Async iterator & context manager for a live Solana PubSub subscription."""

    __slots__ = (
        "_client",
        "subscription_id",
        "_unsubscribe_method",
        "_queue",
        "_closed",
    )

    def __init__(
        self,
        client: AsyncWebSocketClient,
        subscription_id: int,
        unsubscribe_method: str,
        queue: asyncio.Queue[Any],
    ) -> None:
        self._client = client
        self.subscription_id = subscription_id
        self._unsubscribe_method = unsubscribe_method
        self._queue = queue
        self._closed = False

    async def recv(self, timeout: float | None = None) -> Any:
        """Wait for the next notification on this subscription."""
        if timeout is None:
            item = await self._queue.get()
        else:
            item = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        if item is _STREAM_CLOSED:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item

    async def unsubscribe(self) -> bool:
        """Unsubscribe from the Solana node and release local queue resources."""
        if self._closed:
            return True
        self._closed = True
        return await self._client._unsubscribe(
            self._unsubscribe_method, self.subscription_id
        )

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        if self._closed and self._queue.empty():
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _STREAM_CLOSED:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.unsubscribe()


_STREAM_CLOSED = object()


class AsyncWebSocketClient:
    """Multiplexed pure-Python Solana PubSub WebSocket client.

    Usage::

        async with AsyncWebSocketClient("https://api.devnet.solana.com") as ws:
            async with ws.slot_subscribe() as slots:
                async for slot_info in slots:
                    print(slot_info)
                    break
    """

    def __init__(
        self,
        endpoint: str,
        *,
        ping_interval: float | None = 20.0,
        ping_timeout: float | None = 20.0,
        close_timeout: float = 10.0,
        max_size: int | None = 16 * 1024 * 1024,
        additional_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.endpoint = normalize_ws_endpoint(endpoint)
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.close_timeout = close_timeout
        self.max_size = max_size
        self.additional_headers = (
            dict(additional_headers) if additional_headers else None
        )

        self._ws: ClientConnection | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._request_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._subscriptions: dict[int, asyncio.Queue[Any]] = {}
        # Buffer notifications that arrive before the subscribe response is processed.
        self._early_notifications: dict[int, list[Any]] = {}

    @property
    def is_connected(self) -> bool:
        return (
            self._ws is not None
            and self._recv_task is not None
            and not self._recv_task.done()
        )

    async def connect(self) -> AsyncWebSocketClient:
        if self._ws is not None:
            return self
        self._ws = await websockets.connect(
            self.endpoint,
            ping_interval=self.ping_interval,
            ping_timeout=self.ping_timeout,
            close_timeout=self.close_timeout,
            max_size=self.max_size,
            additional_headers=self.additional_headers,
        )
        self._recv_task = asyncio.create_task(self._receive_loop())
        return self

    async def close(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        task = self._recv_task
        self._recv_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RPCRequestError("WebSocket connection closed"))
        self._pending.clear()
        for queue in self._subscriptions.values():
            queue.put_nowait(_STREAM_CLOSED)
        self._subscriptions.clear()
        self._early_notifications.clear()

    async def __aenter__(self) -> AsyncWebSocketClient:
        return await self.connect()

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def _receive_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw_message in self._ws:
                payload = json.loads(raw_message)
                if not isinstance(payload, dict):
                    continue
                if "id" in payload and payload["id"] in self._pending:
                    req_id = payload["id"]
                    future = self._pending.pop(req_id)
                    if not future.done():
                        if "error" in payload and payload["error"]:
                            err = payload["error"]
                            future.set_exception(
                                RPCRequestError(
                                    f"RPC Error {err.get('code')}: {err.get('message')}",
                                    code=err.get("code"),
                                    data=err.get("data"),
                                    error=err,
                                    response=payload,
                                )
                            )
                        else:
                            future.set_result(payload.get("result"))
                elif "method" in payload and "params" in payload:
                    params = payload["params"]
                    sub_id = params.get("subscription")
                    result = params.get("result")
                    if sub_id is None:
                        continue
                    queue = self._subscriptions.get(sub_id)
                    if queue is not None:
                        queue.put_nowait(result)
                    else:
                        self._early_notifications.setdefault(sub_id, []).append(result)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()
            for queue in self._subscriptions.values():
                queue.put_nowait(error)
            self._subscriptions.clear()

    async def _send_rpc(self, method: str, params: list[Any] | None = None) -> Any:
        if self._ws is None:
            await self.connect()
        assert self._ws is not None
        self._request_id += 1
        req_id = self._request_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future
        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": _encode_param(params or []),
        }
        try:
            await self._ws.send(json.dumps(request, separators=(",", ":")))
            return await future
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def _subscribe(
        self,
        subscribe_method: str,
        unsubscribe_method: str,
        params: list[Any] | None = None,
    ) -> Subscription:
        sub_id = await self._send_rpc(subscribe_method, params)
        if not isinstance(sub_id, int):
            raise RPCRequestError(
                f"{subscribe_method} did not return a subscription id",
                data=sub_id,
            )
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self._subscriptions[sub_id] = queue
        early = self._early_notifications.pop(sub_id, None)
        if early:
            for item in early:
                queue.put_nowait(item)
        return Subscription(self, sub_id, unsubscribe_method, queue)

    async def _unsubscribe(self, unsubscribe_method: str, subscription_id: int) -> bool:
        queue = self._subscriptions.pop(subscription_id, None)
        if queue is not None:
            queue.put_nowait(_STREAM_CLOSED)
        if self._ws is None:
            return True
        try:
            result = await self._send_rpc(unsubscribe_method, [subscription_id])
            return bool(result)
        except Exception:
            return False

    # ========================================================================
    # Solana PubSub Subscription Methods
    # ========================================================================

    async def account_subscribe(
        self,
        public_key: PublicKeyLike,
        *,
        commitment: Commitment | None = None,
        encoding: str = "base64",
    ) -> Subscription:
        """Subscribe to lamport or data changes on a specific account."""
        config: dict[str, Any] = {"encoding": encoding}
        if commitment is not None:
            config.update(validate_commitment(commitment))
        return await self._subscribe(
            "accountSubscribe",
            "accountUnsubscribe",
            [str(public_key), config],
        )

    async def block_subscribe(
        self,
        filter_: str | dict[str, Any] = "all",
        *,
        commitment: Commitment | None = None,
        encoding: str = "json",
        transaction_details: str = "full",
        show_rewards: bool | None = None,
        max_supported_transaction_version: int | None = 0,
    ) -> Subscription:
        """Subscribe to full block notifications (requires validator support)."""
        config: dict[str, Any] = {
            "encoding": encoding,
            "transactionDetails": transaction_details,
        }
        if commitment is not None:
            config.update(validate_commitment(commitment))
        if show_rewards is not None:
            config["showRewards"] = show_rewards
        if max_supported_transaction_version is not None:
            config["maxSupportedTransactionVersion"] = max_supported_transaction_version
        return await self._subscribe(
            "blockSubscribe",
            "blockUnsubscribe",
            [filter_, config],
        )

    async def logs_subscribe(
        self,
        filter_: str | PublicKey | dict[str, Any] = "all",
        *,
        commitment: Commitment | None = None,
    ) -> Subscription:
        """Subscribe to transaction logs.

        ``filter_`` may be ``"all"``, ``"allWithVotes"``, a :class:`PublicKey`
        (automatically wrapped in ``{"mentions": [str(pk)]}``), or a filter dict.
        """
        normalized_filter: Any = (
            {"mentions": [str(filter_)]} if isinstance(filter_, PublicKey) else filter_
        )
        params: list[Any] = [normalized_filter]
        if commitment is not None:
            params.append(validate_commitment(commitment))
        return await self._subscribe("logsSubscribe", "logsUnsubscribe", params)

    async def program_subscribe(
        self,
        program_id: PublicKeyLike,
        *,
        commitment: Commitment | None = None,
        encoding: str = "base64",
        filters: list[dict[str, Any]] | None = None,
    ) -> Subscription:
        """Subscribe to updates for all accounts owned by ``program_id``."""
        config: dict[str, Any] = {"encoding": encoding}
        if commitment is not None:
            config.update(validate_commitment(commitment))
        if filters is not None:
            config["filters"] = filters
        return await self._subscribe(
            "programSubscribe",
            "programUnsubscribe",
            [str(program_id), config],
        )

    async def root_subscribe(self) -> Subscription:
        """Subscribe to notifications whenever the validator sets a new root."""
        return await self._subscribe("rootSubscribe", "rootUnsubscribe", [])

    async def signature_subscribe(
        self,
        signature: str,
        *,
        commitment: Commitment | None = None,
        enable_received_notification: bool | None = None,
    ) -> Subscription:
        """Subscribe to confirmation status updates for a transaction signature."""
        params: list[Any] = [signature]
        config: dict[str, Any] = {}
        if commitment is not None:
            config.update(validate_commitment(commitment))
        if enable_received_notification is not None:
            config["enableReceivedNotification"] = enable_received_notification
        if config:
            params.append(config)
        return await self._subscribe(
            "signatureSubscribe", "signatureUnsubscribe", params
        )

    async def slot_subscribe(self) -> Subscription:
        """Subscribe to slot notifications as the validator processes slots."""
        return await self._subscribe("slotSubscribe", "slotUnsubscribe", [])

    async def slots_updates_subscribe(self) -> Subscription:
        """Subscribe to detailed slot lifecycle updates."""
        return await self._subscribe(
            "slotsUpdatesSubscribe", "slotsUpdatesUnsubscribe", []
        )

    async def vote_subscribe(self) -> Subscription:
        """Subscribe to validator vote notifications (requires validator flag)."""
        return await self._subscribe("voteSubscribe", "voteUnsubscribe", [])

    # ========================================================================
    # High-level helpers
    # ========================================================================

    async def confirm_signature(
        self,
        signature: str,
        *,
        commitment: Commitment = "confirmed",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Wait for a transaction signature to reach ``commitment`` over WebSockets.

        Raises :class:`RPCRequestError` if the transaction failed on-chain or
        ``TimeoutError`` if ``timeout`` seconds elapse first.
        """
        async with await self.signature_subscribe(
            signature, commitment=commitment
        ) as sub:
            notification = await sub.recv(timeout=timeout)
        value = (
            notification.get("value")
            if isinstance(notification, dict)
            else notification
        )
        if isinstance(value, dict) and value.get("err") is not None:
            raise RPCRequestError(
                f"Transaction {signature} failed",
                data=value["err"],
                response=notification,
            )
        return notification


__all__ = [
    "AsyncWebSocketClient",
    "Subscription",
    "normalize_ws_endpoint",
]
