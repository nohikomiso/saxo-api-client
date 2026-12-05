"""Generic async WebSocket connection and reconnect runner for Saxo streaming."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
import websockets.exceptions

from .stream import build_ws_connect_url, decode_ws_msg

logger = logging.getLogger(__name__)

MessageCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
ConnectCallback = Callable[[bool], Awaitable[None] | None]
InvalidStatusCallback = Callable[[websockets.exceptions.InvalidStatus, str], Awaitable[None] | None]
PauseCheck = Callable[[bool], float | None]


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


class SaxoWebSocketRunner:
    """Async WebSocket streaming runner with Saxo frame decoding and backoff reconnect.

    Supports both:
    - bounded-time polling slices via :meth:`listen_once`
    - persistent reconnect loops via :meth:`run`
    """

    def __init__(
        self,
        *,
        ws_base_url: str,
        context_id: str,
        token_provider: Callable[[], str | None],
        on_message: MessageCallback,
        on_connected: ConnectCallback | None = None,
        on_invalid_status: InvalidStatusCallback | None = None,
        pause_check: PauseCheck | None = None,
        base_retry_delay: float = 2.0,
        max_retries: int = 20,
        max_retry_delay: float = 60.0,
        conflict_409_delay: float = 5.0,
    ) -> None:
        self.ws_base_url = ws_base_url
        self.context_id = context_id
        self.token_provider = token_provider
        self.on_message = on_message
        self.on_connected = on_connected
        self.on_invalid_status = on_invalid_status
        self.pause_check = pause_check
        self.base_retry_delay = float(base_retry_delay)
        self.max_retries = int(max_retries)
        self.max_retry_delay = float(max_retry_delay)
        self.conflict_409_delay = float(conflict_409_delay)

        self.websocket: Any = None
        self.last_connection_status: int | None = None
        self._has_connected_once = False

    def connect_url(self, *, message_id: int | None = None) -> str:
        if not self.context_id:
            raise ValueError("context_id must be a non-empty string")
        return build_ws_connect_url(self.ws_base_url, self.context_id, message_id=message_id)

    async def connect(self, *, message_id: int | None = None) -> bool:
        """Open a single WebSocket connection."""
        self.last_connection_status = None
        ws_url = self.connect_url(message_id=message_id)
        token = self.token_provider()
        if not token:
            logger.warning("[WS] Missing access token for WebSocket connection")
            return False
        headers = {"Authorization": f"Bearer {token}"}
        try:
            self.websocket = await websockets.connect(ws_url, additional_headers=headers)
            return True
        except websockets.exceptions.InvalidStatus as exc:
            self.last_connection_status = exc.response.status_code
            if self.on_invalid_status is not None:
                await _maybe_await(self.on_invalid_status(exc, ws_url))
            else:
                logger.error("[WS] Connection failed (HTTP %s): %s", exc.response.status_code, exc)
            return False
        except Exception as exc:
            logger.error("[WS] Connection failed: %s", exc)
            return False

    async def close(self) -> None:
        """Close the active WebSocket connection if open."""
        try:
            if self.websocket is not None:
                await self.websocket.close()
                self.websocket = None
        except Exception as exc:
            logger.error("[WS] Error closing: %s", exc)

    async def _dispatch_raw(self, raw_message: str | bytes) -> None:
        raw_bytes = raw_message.encode("utf-8") if isinstance(raw_message, str) else raw_message
        for decoded in decode_ws_msg(raw_bytes):
            await _maybe_await(self.on_message(decoded))

    async def drain_messages(self) -> None:
        """Read and dispatch frames from the current connection until closed."""
        if self.websocket is None:
            logger.error("[WS] WebSocket not connected")
            return
        try:
            async for raw_message in self.websocket:
                await self._dispatch_raw(raw_message)
        except asyncio.CancelledError:
            raise
        except websockets.exceptions.ConnectionClosed:
            logger.warning("[WS] Connection closed")
        except Exception as exc:
            logger.error("[WS] Message loop error: %s", exc)

    async def listen_once(
        self,
        *,
        timeout_seconds: float,
        stop_check: Callable[[], bool] | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Connect, read WS frames for up to ``timeout_seconds``, and close cleanly.

        Returns ``True`` if the listen window completed normally (including timeout),
        or ``False`` if connection/streaming failed.
        """
        ws_url = self.connect_url(message_id=message_id)
        token = self.token_provider()
        if not token:
            return False
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with websockets.connect(ws_url, additional_headers=headers) as ws:
                deadline = time.monotonic() + max(0.0, float(timeout_seconds))
                while time.monotonic() < deadline and not (stop_check and stop_check()):
                    remaining = max(0.1, deadline - time.monotonic())
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except TimeoutError:
                        break
                    await self._dispatch_raw(raw)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[WS] listen_once failed: %s", exc)
            return False

    @staticmethod
    async def interruptible_sleep(
        seconds: float,
        shutdown_check: Callable[[], bool],
        *,
        step: float = 0.5,
    ) -> bool:
        """Sleep up to ``seconds`` unless ``shutdown_check()`` turns True."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, seconds)
        while True:
            if shutdown_check():
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(step, remaining))

    async def run(
        self,
        *,
        shutdown_check: Callable[[], bool],
        running_check: Callable[[], bool] | None = None,
    ) -> None:
        """Persistent streaming loop with pause checks, reconnect notification, and backoff."""
        retry_count = 0
        is_running = running_check or (lambda: True)

        while is_running() and not shutdown_check():
            try:
                if self.pause_check is not None:
                    pause_sec = self.pause_check(False)
                    if pause_sec is not None and pause_sec > 0:
                        if await self.interruptible_sleep(pause_sec, shutdown_check, step=1.0):
                            break
                        continue

                if not await self.connect():
                    if self.last_connection_status == 409:
                        if await self.interruptible_sleep(self.conflict_409_delay, shutdown_check):
                            break
                        retry_count += 1
                        continue
                    raise ConnectionError("WebSocket connection failed")

                is_reconnect = self._has_connected_once
                self._has_connected_once = True
                if self.on_connected is not None:
                    await _maybe_await(self.on_connected(is_reconnect))

                await self.drain_messages()
                if shutdown_check():
                    await self.close()
                    return
                await self.close()
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception as exc:
                if shutdown_check():
                    await self.close()
                    return

                if self.pause_check is not None:
                    pause_sec = self.pause_check(True)
                    if pause_sec is not None and pause_sec > 0:
                        await self.close()
                        if await self.interruptible_sleep(pause_sec, shutdown_check, step=1.0):
                            break
                        retry_count = 0
                        continue

                logger.error("[WS] Streaming error: %s", exc)
                await self.close()
                retry_count += 1
                if retry_count < self.max_retries:
                    delay = min(self.max_retry_delay, self.base_retry_delay**retry_count)
                    if await self.interruptible_sleep(delay, shutdown_check):
                        break
                else:
                    logger.error("[WS] Max retries exceeded")
                    return

        await self.close()
