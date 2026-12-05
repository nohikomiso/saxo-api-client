"""Tests for saxo_api_client.contrib.ws.projection and SaxoWebSocketRunner."""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any
from unittest.mock import patch

from saxo_api_client.contrib.ws import (
    HEARTBEAT_REF,
    RESET_SUBSCRIPTIONS_REF,
    ProjectedBalances,
    ProjectedBook,
    SaxoWebSocketRunner,
    apply_balances_stream_payload,
    apply_stream_payload,
    handle_control_message,
)
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response


def _encode_ws_frame(refid: str, payload: Any, *, msg_id: int = 1) -> bytes:
    ref_bytes = refid.encode("utf-8")
    body_bytes = json.dumps(payload).encode("utf-8")
    return struct.pack(
        f"<QH B{len(ref_bytes)}s Bi{len(body_bytes)}s".replace(" ", ""),
        msg_id,
        0,
        len(ref_bytes),
        ref_bytes,
        0,
        len(body_bytes),
        body_bytes,
    )


def test_projected_book_snapshot_delta_and_reset() -> None:
    book = ProjectedBook()
    book.apply_snapshot_positions([{"PositionId": "p1", "PositionBase": {"Amount": 100, "Status": "Open"}}])
    book.apply_snapshot_orders([{"OrderId": "o1", "Status": "Working"}])

    res = apply_stream_payload(
        book,
        "POS",
        {"PositionId": "p1", "PositionBase": {"Amount": 50}},
        positions_ref="POS",
        orders_ref="ORD",
    )
    assert res.kind == "position"
    assert book.positions["p1"]["PositionBase"]["Amount"] == 50

    res_ord = apply_stream_payload(
        book,
        "ORD",
        {"OrderId": "o1", "Status": "Filled"},
        positions_ref="POS",
        orders_ref="ORD",
    )
    assert res_ord.kind == "order"
    assert "o1" not in book.orders

    hb = handle_control_message(book, HEARTBEAT_REF, {})
    assert hb.cleared is False
    assert "p1" in book.positions

    rst = apply_stream_payload(book, RESET_SUBSCRIPTIONS_REF, {}, positions_ref="POS", orders_ref="ORD")
    assert rst.kind == "control"
    assert rst.control is not None
    assert rst.control.cleared is True
    assert book.positions == {}
    assert book.orders == {}


def test_projected_balances_delta_and_reset() -> None:
    bal = ProjectedBalances()
    bal.apply_snapshot({"CashBalance": 100.0, "TotalValue": 200.0})
    r1 = apply_balances_stream_payload(bal, "BAL", {"CashBalance": 120.0, "TotalValue": None}, balances_ref="BAL")
    assert r1.kind == "balance"
    assert bal.balance == {"CashBalance": 120.0}

    r2 = apply_balances_stream_payload(bal, RESET_SUBSCRIPTIONS_REF, None, balances_ref="BAL")
    assert r2.kind == "control"
    assert r2.cleared is True
    assert bal.balance == {}


def test_runner_listen_once_dispatches_decoded_messages() -> None:
    frame = _encode_ws_frame("POS_MAIN", {"PositionId": "p1"})
    received: list[dict[str, Any]] = []

    class _FakeWs:
        def __init__(self) -> None:
            self._items = [frame]

        async def __aenter__(self) -> _FakeWs:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def recv(self) -> bytes:
            if self._items:
                return self._items.pop(0)
            await asyncio.sleep(0.2)
            raise TimeoutError

    runner = SaxoWebSocketRunner(
        ws_base_url="wss://sim-streaming.saxobank.com/sim",
        context_id="ctx-1",
        token_provider=lambda: "tok-1",
        on_message=lambda msg: received.append(msg),
    )

    with patch("saxo_api_client.contrib.ws.runner.websockets.connect", return_value=_FakeWs()):
        ok = asyncio.run(runner.listen_once(timeout_seconds=0.05))

    assert ok is True
    assert len(received) == 1
    assert received[0]["refid"] == "POS_MAIN"
    assert received[0]["msg"] == {"PositionId": "p1"}


def test_runner_reconnect_notifies_on_connected_and_handles_409() -> None:
    connects: list[bool] = []
    invalid_statuses: list[int] = []
    stop_flag = {"stop": False}

    class _StreamWs:
        def __init__(self, frames: list[bytes]) -> None:
            self._frames = list(frames)

        def __aiter__(self) -> _StreamWs:
            return self

        async def __anext__(self) -> bytes:
            if not self._frames:
                raise StopAsyncIteration
            return self._frames.pop(0)

        async def close(self) -> None:
            return None

    err_409 = InvalidStatus(Response(status_code=409, reason_phrase="Conflict", headers=Headers()))
    attempts = {"n": 0}

    async def _fake_connect(*_args: object, **_kwargs: object) -> _StreamWs:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _StreamWs([_encode_ws_frame("PRICE_42", {"Uic": 42})])
        if attempts["n"] == 2:
            raise err_409
        stop_flag["stop"] = True
        return _StreamWs([])

    seen: list[str] = []
    runner = SaxoWebSocketRunner(
        ws_base_url="wss://sim-streaming.saxobank.com/sim",
        context_id="ctx-1",
        token_provider=lambda: "tok-1",
        on_message=lambda m: seen.append(m["refid"]),
        on_connected=lambda is_reconn: connects.append(is_reconn),
        on_invalid_status=lambda exc, _url: invalid_statuses.append(exc.response.status_code),
        conflict_409_delay=0.0,
        base_retry_delay=0.0,
    )

    with patch("saxo_api_client.contrib.ws.runner.websockets.connect", side_effect=_fake_connect):
        asyncio.run(runner.run(shutdown_check=lambda: stop_flag["stop"]))

    assert connects == [False, True]
    assert invalid_statuses == [409]
    assert seen == ["PRICE_42"]


def test_runner_pause_check_skips_connect_when_paused() -> None:
    calls = {"pauses": 0}
    stop_flag = {"stop": False}

    def _pause(_on_error: bool) -> float | None:
        calls["pauses"] += 1
        stop_flag["stop"] = True
        return 0.01

    runner = SaxoWebSocketRunner(
        ws_base_url="wss://sim-streaming.saxobank.com/sim",
        context_id="ctx-1",
        token_provider=lambda: "tok-1",
        on_message=lambda _m: None,
        pause_check=_pause,
    )
    with patch("saxo_api_client.contrib.ws.runner.websockets.connect") as conn_mock:
        asyncio.run(runner.run(shutdown_check=lambda: stop_flag["stop"]))
    assert calls["pauses"] == 1
    conn_mock.assert_not_called()
