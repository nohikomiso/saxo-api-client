"""Saxo OpenAPI WebSocket helpers (frame decode, connect URL, delta merge, projections, runner)."""

from .delta import deep_merge_saxo_delta, extract_balance_snapshot, extract_snapshot_rows
from .projection import (
    TERMINAL_ORDER_STATUSES,
    BalancesStreamPayloadResult,
    ControlMessageResult,
    ProjectedBalances,
    ProjectedBook,
    StreamPayloadKind,
    StreamPayloadResult,
    apply_balances_stream_payload,
    apply_stream_payload,
    clear_balances_projection,
    clear_projection,
    handle_control_message,
    is_balances_reset_subscriptions,
    is_reset_subscriptions,
)
from .runner import SaxoWebSocketRunner
from .stream import (
    HEARTBEAT_REF,
    RESET_SUBSCRIPTIONS_REF,
    build_ws_connect_url,
    decode_ws_msg,
)

__all__ = [
    "HEARTBEAT_REF",
    "RESET_SUBSCRIPTIONS_REF",
    "TERMINAL_ORDER_STATUSES",
    "BalancesStreamPayloadResult",
    "ControlMessageResult",
    "ProjectedBalances",
    "ProjectedBook",
    "SaxoWebSocketRunner",
    "StreamPayloadKind",
    "StreamPayloadResult",
    "apply_balances_stream_payload",
    "apply_stream_payload",
    "build_ws_connect_url",
    "clear_balances_projection",
    "clear_projection",
    "decode_ws_msg",
    "deep_merge_saxo_delta",
    "extract_balance_snapshot",
    "extract_snapshot_rows",
    "handle_control_message",
    "is_balances_reset_subscriptions",
    "is_reset_subscriptions",
]
