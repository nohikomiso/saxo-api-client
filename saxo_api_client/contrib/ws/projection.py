"""Saxo OpenAPI WebSocket in-memory state projections (Positions/Orders & Balances)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from .delta import deep_merge_saxo_delta
from .stream import HEARTBEAT_REF, RESET_SUBSCRIPTIONS_REF

TERMINAL_ORDER_STATUSES = frozenset({"Filled", "Cancelled", "Expired", "Rejected"})

StreamPayloadKind = Literal["control", "position", "order", "unknown"]


@dataclass(frozen=True)
class ControlMessageResult:
    """Outcome of handling a WS control message."""

    refid: str
    cleared: bool


@dataclass(frozen=True)
class StreamPayloadResult:
    """Outcome of routing a single portfolio WS payload into ``ProjectedBook``."""

    kind: StreamPayloadKind
    control: ControlMessageResult | None = None


@dataclass(frozen=True)
class BalancesStreamPayloadResult:
    """Outcome of routing a single balances WS payload into ``ProjectedBalances``."""

    kind: str
    cleared: bool = False


@dataclass
class ProjectedBook:
    """In-memory portfolio projection from Snapshot + WS deltas (deep-merge per entity id)."""

    positions: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    resets: list[dict[str, Any]] = field(default_factory=list)

    def log(self, kind: str, **extra: Any) -> None:
        self.events.append({"ts": datetime.now(UTC).isoformat(), "kind": kind, **extra})

    def apply_snapshot_positions(self, rows: list[dict[str, Any]]) -> None:
        self.positions.clear()
        for row in rows:
            pid = str(row.get("PositionId") or "")
            if pid:
                self.positions[pid] = row
        self.log("snapshot_positions", count=len(self.positions))

    def apply_snapshot_orders(self, rows: list[dict[str, Any]]) -> None:
        self.orders.clear()
        for row in rows:
            oid = str(row.get("OrderId") or "")
            if oid:
                self.orders[oid] = row
        self.log("snapshot_orders", count=len(self.orders))

    def apply_position_delta(self, payload: Any) -> None:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if item is None:
                self.log("position_delta_null_item")
                continue
            if not isinstance(item, dict):
                self.log("position_delta_non_dict", type=type(item).__name__)
                continue
            pid = str(item.get("PositionId") or "")
            if not pid:
                self.log("position_delta_missing_id", keys=list(item.keys())[:12])
                continue
            # Saxo list streaming: deletion is signaled by __meta_deleted=true
            if item.get("__meta_deleted") is True:
                self.positions.pop(pid, None)
                self.log("position_deleted_meta", position_id=pid)
                continue
            status = None
            base = item.get("PositionBase")
            if isinstance(base, dict):
                status = base.get("Status")
            if item.get("PositionBase") is None and set(item.keys()) <= {"PositionId"}:
                self.positions.pop(pid, None)
                self.log("position_deleted_sparse", position_id=pid)
                continue
            if status == "Closed":
                self.positions.pop(pid, None)
                self.log("position_deleted_closed", position_id=pid)
                continue
            prev = self.positions.get(pid, {})
            merged = deep_merge_saxo_delta(prev, item)
            merged.pop("__meta_deleted", None)
            base_merged = merged.get("PositionBase")
            if isinstance(base_merged, dict):
                merged_status = base_merged.get("Status")
                if merged_status == "Closed":
                    self.positions.pop(pid, None)
                    self.log("position_deleted_closed_merged", position_id=pid)
                    continue
                amount = base_merged.get("Amount")
                if amount is not None:
                    try:
                        if abs(float(amount)) < 1e-12:
                            self.positions.pop(pid, None)
                            self.log("position_deleted_zero_amount", position_id=pid)
                            continue
                    except (TypeError, ValueError):
                        pass
            self.positions[pid] = merged
            self.log("position_upsert", position_id=pid, keys=list(item.keys()))

    def apply_order_delta(self, payload: Any) -> None:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if item is None:
                self.log("order_delta_null_item")
                continue
            if not isinstance(item, dict):
                self.log("order_delta_non_dict", type=type(item).__name__)
                continue
            oid = str(item.get("OrderId") or "")
            if not oid:
                self.log("order_delta_missing_id", keys=list(item.keys())[:12])
                continue
            if item.get("__meta_deleted") is True:
                self.orders.pop(oid, None)
                self.log("order_deleted_meta", order_id=oid)
                continue
            status = item.get("Status")
            if set(item.keys()) <= {"OrderId"}:
                self.orders.pop(oid, None)
                self.log("order_deleted_sparse", order_id=oid)
                continue
            if status in TERMINAL_ORDER_STATUSES:
                self.orders.pop(oid, None)
                self.log("order_deleted_terminal", order_id=oid, status=status)
                continue
            prev = self.orders.get(oid, {})
            merged = deep_merge_saxo_delta(prev, item)
            merged.pop("__meta_deleted", None)
            self.orders[oid] = merged
            self.log("order_upsert", order_id=oid, status=status, keys=list(item.keys()))


@dataclass
class ProjectedBalances:
    """Single-object balance projection (not id-keyed like positions/orders)."""

    balance: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    resets: list[dict[str, Any]] = field(default_factory=list)

    def log(self, kind: str, **extra: Any) -> None:
        self.events.append({"ts": datetime.now(UTC).isoformat(), "kind": kind, **extra})

    def apply_snapshot(self, snapshot: dict[str, Any] | None) -> None:
        """Replace local balance from subscription Snapshot."""
        self.balance.clear()
        if snapshot:
            self.balance = dict(snapshot)
            self.balance.pop("__meta_deleted", None)
        self.log("snapshot_balances", field_count=len(self.balance))

    def apply_delta(self, payload: Any) -> None:
        """Deep-merge WS delta; honor ``__meta_deleted`` and sparse clears."""
        if payload is None:
            self.log("balance_delta_null")
            return
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if item is None:
                self.log("balance_delta_null_item")
                continue
            if not isinstance(item, dict):
                self.log("balance_delta_non_dict", type=type(item).__name__)
                continue
            self._apply_delta_item(item)

    def _apply_delta_item(self, item: dict[str, Any]) -> None:
        if item.get("__meta_deleted") is True:
            self.balance.clear()
            self.log("balance_deleted_meta")
            return
        if not item:
            self.balance.clear()
            self.log("balance_deleted_empty")
            return
        prev = dict(self.balance)
        merged = deep_merge_saxo_delta(prev, item)
        merged.pop("__meta_deleted", None)
        self.balance = merged
        self.log("balance_upsert", keys=list(item.keys())[:12])


def clear_projection(book: ProjectedBook) -> None:
    """Drop all projected entities (mandated before Snapshot re-apply after reset)."""
    book.positions.clear()
    book.orders.clear()
    book.log("reset_clear_projection")


def handle_control_message(
    book: ProjectedBook,
    refid: str,
    payload: Any,
) -> ControlMessageResult:
    """Handle Saxo control refs; reset clears the book, heartbeat is a no-op hook."""
    book.resets.append({"refid": refid, "msg": payload})
    book.log("control", refid=refid)

    if refid == RESET_SUBSCRIPTIONS_REF:
        clear_projection(book)
        return ControlMessageResult(refid=refid, cleared=True)

    if refid == HEARTBEAT_REF:
        book.log("heartbeat", refid=refid)
        return ControlMessageResult(refid=refid, cleared=False)

    return ControlMessageResult(refid=refid, cleared=False)


def is_reset_subscriptions(ref_id: str) -> bool:
    return ref_id == RESET_SUBSCRIPTIONS_REF


def apply_stream_payload(
    book: ProjectedBook,
    ref_id: str,
    payload: Any,
    *,
    positions_ref: str,
    orders_ref: str,
) -> StreamPayloadResult:
    """Route a WS ref/payload to control vs position vs order handlers."""
    if ref_id.startswith("_"):
        control = handle_control_message(book, ref_id, payload)
        return StreamPayloadResult(kind="control", control=control)

    if ref_id == positions_ref:
        book.apply_position_delta(payload)
        return StreamPayloadResult(kind="position", control=None)

    if ref_id == orders_ref:
        book.apply_order_delta(payload)
        return StreamPayloadResult(kind="order", control=None)

    book.log("unknown_ref", refid=ref_id)
    return StreamPayloadResult(kind="unknown", control=None)


def clear_balances_projection(balances: ProjectedBalances) -> None:
    balances.balance.clear()
    balances.log("reset_clear_projection")


def is_balances_reset_subscriptions(ref_id: str) -> bool:
    return ref_id == RESET_SUBSCRIPTIONS_REF


def apply_balances_stream_payload(
    balances: ProjectedBalances,
    ref_id: str,
    payload: Any,
    *,
    balances_ref: str,
) -> BalancesStreamPayloadResult:
    if ref_id.startswith("_"):
        balances.resets.append({"refid": ref_id, "msg": payload})
        balances.log("control", refid=ref_id)
        if ref_id == RESET_SUBSCRIPTIONS_REF:
            clear_balances_projection(balances)
            return BalancesStreamPayloadResult(kind="control", cleared=True)
        return BalancesStreamPayloadResult(kind="control", cleared=False)
    if ref_id == balances_ref:
        balances.apply_delta(payload)
        return BalancesStreamPayloadResult(kind="balance", cleared=False)
    balances.log("unknown_ref", refid=ref_id)
    return BalancesStreamPayloadResult(kind="unknown", cleared=False)
