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
from .core.rpc import unwrap_rpc_envelope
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
    local_hosts = ("localhost", "127.0.0.1", "0.0.0.0", "::1")
    if parsed.port == 8899 and parsed.hostname in local_hosts:
        netloc = f"{netloc.removesuffix(':8899')}:8900"
    return urlunsplit((ws_scheme, netloc, parsed.path, parsed.query, parsed.fragment))


class Subscription:
    """Async iterator & context manager for a live Solana PubSub subscription.

    If the connection drops, waiting and later reads raise
    :class:`RPCRequestError`. Subscriptions are not restored automatically, so
    subscribe again on the same client, which reconnects.
    """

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
        async with asyncio.timeout(timeout):
            item = await self._queue.get()
        if item is _STREAM_CLOSED or isinstance(item, Exception):
            # Keep the end marker so other and later readers wake up too.
            self._queue.put_nowait(item)
            raise StopAsyncIteration if item is _STREAM_CLOSED else item
        return item

    async def unsubscribe(self) -> bool:
        """Unsubscribe from the Solana node and release local queue resources."""
        if self._closed:
            return True
        self._closed = True
        return await self._client._unsubscribe(
            self._unsubscribe_method, self.subscription_id, self._queue
        )

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        if self._closed and self._queue.empty():
            raise StopAsyncIteration
        return await self.recv()

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.unsubscribe()


_STREAM_CLOSED = object()


class AsyncWebSocketClient:
    """Multiplexed pure-Python Solana PubSub WebSocket client.

    Usage::

        async with AsyncWebSocketClient("https://api.devnet.solana.com") as ws:
            async with await ws.slot_subscribe() as slots:
                async for slot_info in slots:
                    print(slot_info)
                    break

    Args:
        endpoint: RPC URL (``http``, ``https``, ``ws`` or ``wss``).
        max_queue_size: Notifications kept per subscription. When a slow reader
            fills the queue the oldest ones are dropped. ``None`` is unbounded.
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
        max_queue_size: int | None = None,
    ) -> None:
        if max_queue_size is not None and max_queue_size < 1:
            raise ValueError("max_queue_size must be at least 1")
        self.endpoint = normalize_ws_endpoint(endpoint)
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.close_timeout = close_timeout
        self.max_size = max_size
        self.additional_headers = (
            dict(additional_headers) if additional_headers else None
        )
        self.max_queue_size = max_queue_size

        self._ws: ClientConnection | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._request_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._subscriptions: dict[int, asyncio.Queue[Any]] = {}
        # In-flight subscribe requests, mapped to their unsubscribe method.
        self._subscribing: dict[int, str] = {}
        # Notifications that arrive before their subscribe response.
        self._early_notifications: dict[int, list[Any]] = {}
        self._connect_lock = asyncio.Lock()
        self._cleanup_tasks: set[asyncio.Task[bool]] = set()

    @property
    def is_connected(self) -> bool:
        return (
            self._ws is not None
            and self._recv_task is not None
            and not self._recv_task.done()
        )

    async def connect(self) -> AsyncWebSocketClient:
        """Open the connection, or reopen it if the previous one dropped."""
        async with self._connect_lock:
            if self.is_connected:
                return self
            self._ws = await websockets.connect(
                self.endpoint,
                ping_interval=self.ping_interval,
                ping_timeout=self.ping_timeout,
                close_timeout=self.close_timeout,
                max_size=self.max_size,
                additional_headers=self.additional_headers,
            )
            self._recv_task = asyncio.create_task(self._receive_loop(self._ws))
        return self

    async def close(self) -> None:
        """Close the connection and end every subscription."""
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
        self._end_all(RPCRequestError("WebSocket connection closed"), _STREAM_CLOSED)

    def _end_all(self, error: Exception, marker: Any) -> None:
        """Wake every waiting request with ``error`` and reader with ``marker``."""
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
        for queue in self._subscriptions.values():
            queue.put_nowait(marker)
        self._subscriptions.clear()
        self._subscribing.clear()
        self._early_notifications.clear()

    async def __aenter__(self) -> AsyncWebSocketClient:
        return await self.connect()

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def _receive_loop(self, ws: ClientConnection) -> None:
        cause: Exception | None = None
        try:
            async for raw_message in ws:
                try:
                    payload = json.loads(raw_message)
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    self._handle_message(payload)
        except Exception as error:
            cause = error
        if self._ws is not ws:
            return  # close() was called and ends the subscriptions itself.
        dropped = RPCRequestError(
            f"WebSocket connection lost: {cause or 'closed by the server'}"
        )
        dropped.__cause__ = cause
        self._end_all(dropped, dropped)

    def _handle_message(self, payload: dict[str, Any]) -> None:
        req_id = payload.get("id")
        if req_id in self._pending:
            self._handle_response(req_id, payload)
            return
        params = payload.get("params")
        if "method" not in payload or not isinstance(params, dict):
            return
        sub_id = params.get("subscription")
        if sub_id is None:
            return
        queue = self._subscriptions.get(sub_id)
        if queue is not None:
            self._enqueue(queue, params.get("result"))
        elif self._subscribing:
            self._early_notifications.setdefault(sub_id, []).append(
                params.get("result")
            )

    def _handle_response(self, req_id: int, payload: dict[str, Any]) -> None:
        future = self._pending.pop(req_id)
        unsubscribe_method = self._subscribing.pop(req_id, None)
        try:
            result = unwrap_rpc_envelope(payload)
        except RPCRequestError as error:
            if not future.done():
                future.set_exception(error)
        else:
            if unsubscribe_method is not None and isinstance(result, int):
                # Register here so the next message already finds its queue.
                queue: asyncio.Queue[Any] = asyncio.Queue()
                self._subscriptions[result] = queue
                for item in self._early_notifications.pop(result, []):
                    self._enqueue(queue, item)
                if future.done():  # The caller was cancelled while subscribing.
                    self._discard(unsubscribe_method, result, queue)
            if not future.done():
                future.set_result(result)
        if not self._subscribing:
            self._early_notifications.clear()

    def _enqueue(self, queue: asyncio.Queue[Any], item: Any) -> None:
        if self.max_queue_size is not None and queue.qsize() >= self.max_queue_size:
            queue.get_nowait()
        queue.put_nowait(item)

    def _discard(
        self, unsubscribe_method: str, subscription_id: int, queue: asyncio.Queue[Any]
    ) -> None:
        """Unsubscribe in the background when nobody owns the subscription."""
        task = asyncio.create_task(
            self._unsubscribe(unsubscribe_method, subscription_id, queue)
        )
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _send_rpc(
        self,
        method: str,
        params: list[Any] | None = None,
        *,
        unsubscribe_method: str | None = None,
    ) -> Any:
        if not self.is_connected:
            await self.connect()
        ws = self._ws
        if ws is None:
            raise RPCRequestError("WebSocket connection closed")
        self._request_id += 1
        req_id = self._request_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        if unsubscribe_method is not None:
            self._subscribing[req_id] = unsubscribe_method
        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": _encode_param(params or []),
        }
        try:
            await ws.send(json.dumps(request, separators=(",", ":")))
        except BaseException:
            self._pending.pop(req_id, None)
            self._subscribing.pop(req_id, None)
            raise
        # On cancellation the entry stays, so the late response is still matched.
        try:
            return await future
        except asyncio.CancelledError:
            if unsubscribe_method is not None and not future.cancelled():
                # Cancelled just after the subscription became active.
                sub_id = None if future.exception() else future.result()
                queue = self._subscriptions.get(sub_id)
                if queue is not None:
                    self._discard(unsubscribe_method, sub_id, queue)
            raise

    async def _subscribe(
        self,
        subscribe_method: str,
        unsubscribe_method: str,
        params: list[Any] | None = None,
    ) -> Subscription:
        sub_id = await self._send_rpc(
            subscribe_method, params, unsubscribe_method=unsubscribe_method
        )
        queue = self._subscriptions.get(sub_id) if isinstance(sub_id, int) else None
        if queue is None:
            raise RPCRequestError(
                f"{subscribe_method} did not return an active subscription",
                data=sub_id,
            )
        return Subscription(self, sub_id, unsubscribe_method, queue)

    async def _unsubscribe(
        self,
        unsubscribe_method: str,
        subscription_id: int,
        queue: asyncio.Queue[Any],
    ) -> bool:
        if self._subscriptions.get(subscription_id) is not queue:
            # The connection it belonged to is gone. After a reconnect the same
            # id may name someone else's subscription, so send nothing.
            return True
        del self._subscriptions[subscription_id]
        queue.put_nowait(_STREAM_CLOSED)
        try:
            async with asyncio.timeout(self.close_timeout):
                return bool(await self._send_rpc(unsubscribe_method, [subscription_id]))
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
        data_slice: dict[str, int] | None = None,
    ) -> Subscription:
        """Subscribe to lamport or data changes on a specific account.

        ``data_slice`` is honoured by Agave 4.4 and newer.
        """
        config: dict[str, Any] = {"encoding": encoding}
        if data_slice is not None:
            config["dataSlice"] = data_slice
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
        max_supported_transaction_version: int | None = 1,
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
        Agave 5.0 removed ``"allWithVotes"``.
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
        data_slice: dict[str, int] | None = None,
    ) -> Subscription:
        """Subscribe to updates for all accounts owned by ``program_id``.

        ``data_slice`` is honoured by Agave 4.4 and newer.
        """
        config: dict[str, Any] = {"encoding": encoding}
        if data_slice is not None:
            config["dataSlice"] = data_slice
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
        """Subscribe to validator vote notifications (removed in Agave 5.0)."""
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
        async with asyncio.timeout(timeout):
            async with await self.signature_subscribe(
                signature, commitment=commitment
            ) as sub:
                try:
                    notification = await sub.recv()
                except StopAsyncIteration:
                    raise RPCRequestError(
                        "WebSocket connection closed before transaction "
                        f"{signature} was confirmed"
                    ) from None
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
