"""Saxo OpenAPI WebSocket helpers (frame decode, connect URL, delta merge, snapshots)."""

from .delta import deep_merge_saxo_delta, extract_balance_snapshot, extract_snapshot_rows
from .stream import (
    HEARTBEAT_REF,
    RESET_SUBSCRIPTIONS_REF,
    build_ws_connect_url,
    decode_ws_msg,
)

__all__ = [
    "HEARTBEAT_REF",
    "RESET_SUBSCRIPTIONS_REF",
    "build_ws_connect_url",
    "decode_ws_msg",
    "deep_merge_saxo_delta",
    "extract_balance_snapshot",
    "extract_snapshot_rows",
]
