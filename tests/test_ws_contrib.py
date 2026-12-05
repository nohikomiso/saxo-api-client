"""Tests for saxo_api_client.contrib.ws and SaxoClient streaming subscription methods."""

from __future__ import annotations

from unittest.mock import patch

from saxo_api_client.contrib.client import (
    DEFAULT_ORDER_FIELD_GROUPS,
    DEFAULT_POSITION_FIELD_GROUPS,
    SaxoClient,
)
from saxo_api_client.contrib.ws import (
    HEARTBEAT_REF,
    RESET_SUBSCRIPTIONS_REF,
    build_ws_connect_url,
    deep_merge_saxo_delta,
    extract_balance_snapshot,
    extract_snapshot_rows,
)
from saxo_api_client.exceptions import OpenAPIError


def _client() -> SaxoClient:
    c = SaxoClient(access_token="tok-ws")
    c._client_key = "CK-1"
    c._account_key = "AK-1"
    return c


def test_build_ws_connect_url_formats() -> None:
    assert (
        build_ws_connect_url("wss://sim-streaming.saxobank.com/sim", "ctx1")
        == "wss://sim-streaming.saxobank.com/sim/oapi/streaming/ws/connect?contextId=ctx1"
    )
    assert (
        build_ws_connect_url("wss://live-streaming.saxobank.com/oapi/streaming/ws/connect", "ctx1")
        == "wss://live-streaming.saxobank.com/oapi/streaming/ws/connect?contextId=ctx1"
    )
    assert (
        build_ws_connect_url("wss://sim-streaming.saxobank.com/sim", "ctx1", message_id=42)
        == "wss://sim-streaming.saxobank.com/sim/oapi/streaming/ws/connect?contextId=ctx1&messageid=42"
    )
    assert RESET_SUBSCRIPTIONS_REF == "_resetsubscriptions"
    assert HEARTBEAT_REF == "_heartbeat"


def test_deep_merge_saxo_delta_preserves_and_deletes_none() -> None:
    base = {"PositionId": "p1", "PositionBase": {"Amount": 100, "ExternalReference": "abc"}, "Greeks": {"Delta": 0.5}}
    patch_body = {"PositionBase": {"Amount": 50, "ExternalReference": None}, "Greeks": None}
    merged = deep_merge_saxo_delta(base, patch_body)
    assert merged["PositionBase"] == {"Amount": 50}
    assert "Greeks" not in merged
    assert base["PositionBase"]["ExternalReference"] == "abc"


def test_extract_snapshot_helpers() -> None:
    assert extract_snapshot_rows({"Snapshot": {"Data": [{"PositionId": "p1"}]}}) == [{"PositionId": "p1"}]
    assert extract_snapshot_rows({}) == []

    assert extract_balance_snapshot({"ContextId": "c", "Snapshot": {"CashBalance": 100.0}}) == {"CashBalance": 100.0}
    assert extract_balance_snapshot({"ContextId": "c", "ReferenceId": "BAL", "TotalValue": 50.0}) == {
        "TotalValue": 50.0
    }


def test_subscribe_and_remove_positions_orders_balances() -> None:
    c = _client()
    with patch.object(c._api, "request", return_value={"RefreshRate": 1000, "Snapshot": {"Data": []}}) as req_mock:
        c.subscribe_positions(context_id="ctx-1", reference_id="POS_1", refresh_ms=250, replace_reference_id="POS_0")
        c.subscribe_orders(context_id="ctx-1", reference_id="ORD_1", refresh_ms=250)
        c.subscribe_balances(context_id="ctx-1", reference_id="BAL_1", refresh_ms=500)

    assert len(req_mock.call_args_list) == 3
    pos_ep = req_mock.call_args_list[0][0][0]
    ord_ep = req_mock.call_args_list[1][0][0]
    bal_ep = req_mock.call_args_list[2][0][0]

    assert pos_ep.data["ReplaceReferenceId"] == "POS_0"
    assert pos_ep.data["Arguments"]["FieldGroups"] == list(DEFAULT_POSITION_FIELD_GROUPS)
    assert ord_ep.data["Arguments"]["FieldGroups"] == list(DEFAULT_ORDER_FIELD_GROUPS)
    assert bal_ep.data["Arguments"] == {"ClientKey": "CK-1", "AccountKey": "AK-1"}

    with patch.object(c._api, "request", return_value=None) as rm_mock:
        c.remove_positions_subscription("ctx-1", "POS_1")
        c.remove_orders_subscription("ctx-1", "ORD_1")
    assert rm_mock.call_count == 2

    with patch.object(c._api, "request", side_effect=OpenAPIError(202, "Accepted")):
        assert c.remove_balances_subscription("ctx-1", "BAL_1") is None
