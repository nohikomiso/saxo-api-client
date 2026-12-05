"""Saxo OpenAPI WebSocket snapshot & delta merge primitives."""

from __future__ import annotations

from typing import Any

_BALANCE_META_KEYS = frozenset(
    {
        "ContextId",
        "Format",
        "InactivityTimeout",
        "ReferenceId",
        "RefreshRate",
        "Snapshot",
        "State",
    }
)


def deep_merge_saxo_delta(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a Saxo WS JSON patch into ``base`` (missing keys kept, ``None`` deletes keys)."""
    out = dict(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge_saxo_delta(out[key], value)
        else:
            out[key] = value
    return out


def extract_snapshot_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Return ``Snapshot.Data`` rows from a list-subscription REST response."""
    snapshot = response.get("Snapshot")
    if not isinstance(snapshot, dict):
        return []
    data = snapshot.get("Data")
    return data if isinstance(data, list) else []


def extract_balance_snapshot(sub_response: dict[str, Any]) -> dict[str, Any]:
    """Extract initial balance object from a BalanceSubscriptionCreate response."""
    snap = sub_response.get("Snapshot")
    if isinstance(snap, dict):
        return snap
    flat = {k: v for k, v in sub_response.items() if k not in _BALANCE_META_KEYS}
    return flat if flat else {}
