"""Tests for SaxoClient delegation, scoped balances, ENS bisection, ChangeOrder, and FO recovery."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from saxo_api_client.contrib.client import SaxoClient
from saxo_api_client.exceptions import OpenAPIError


def _client(environment: str = "simulation") -> SaxoClient:
    c = SaxoClient(access_token="tok-a", environment=environment)
    c._account_key = "AK-1"
    c._client_key = "CK-1"
    return c


def test_token_delegation_properties_and_methods() -> None:
    c = _client("live")
    assert c.api is c._api
    assert c.access_token == "tok-a"
    assert c.environment == "live"
    assert c.update_access_token("tok-b") is True
    assert c.access_token == "tok-b"


def test_get_account_balance_scoped_uses_account_balances() -> None:
    c = _client()
    with patch.object(c._api, "request", return_value={"TotalValue": 1000.0}) as req_mock:
        out = c.get_account_balance(client_key="CK-1", account_key="AK-2")
    assert out == {"TotalValue": 1000.0}
    ep = req_mock.call_args[0][0]
    assert ep.params == {"ClientKey": "CK-1", "AccountKey": "AK-2"}


def test_upgrade_trade_level_skips_sim_and_patches_live() -> None:
    sim = _client("simulation")
    res_sim = sim.upgrade_trade_level()
    assert res_sim["skipped"] is True

    live = _client("live")
    with patch.object(live._api, "request", return_value=None) as req_mock:
        res_live = live.upgrade_trade_level("FullTradingAndChat")
    assert res_live["success"] is True
    assert req_mock.call_args[0][0].data == {"TradeLevel": "FullTradingAndChat"}


def test_change_order_and_open_orders_hot_path() -> None:
    c = _client()
    with patch.object(c._api, "request", return_value={"OrderId": "ord-1"}) as req_mock:
        resp = c.change_order(order_id="ord-1", asset_type="FxSpot", amount=1000, order_price=150.5)
    assert resp == {"OrderId": "ord-1"}
    assert req_mock.call_args[0][0].data["OrderPrice"] == 150.5

    with patch.object(c._api, "request", return_value={"Data": []}) as req_mock:
        c.get_open_orders(retry_on_rate_limit=False)
    assert req_mock.call_args.kwargs == {"retry_on_rate_limit": False}


def test_get_order_details_normalizes_data_shapes() -> None:
    c = _client()
    with patch.object(c._api, "request", return_value={"Data": [{"OrderId": "1", "Status": "Filled"}]}):
        assert c.get_order_details("1", retry_on_rate_limit=False) == {"OrderId": "1", "Status": "Filled"}
    with patch.object(c._api, "request", return_value={"Data": {"OrderId": "2"}}):
        assert c.get_order_details("2") == {"OrderId": "2"}


def test_get_order_activities_and_range_bisect() -> None:
    c = _client()
    with patch.object(c._api, "request", return_value={"Data": [{"OrderId": "10", "Status": "FinalFill"}]}) as req_mock:
        rows = c.get_order_activities(order_id="10", retry_on_rate_limit=False)
    assert len(rows) == 1
    assert req_mock.call_args.kwargs == {"retry_on_rate_limit": False}

    # Range bisect when chunk hits page_size=2
    calls: list[tuple[str, str]] = []

    def _fake_request(endpoint: MagicMock, **kwargs: object) -> dict[str, object]:
        calls.append((endpoint.params["FromDateTime"], endpoint.params["ToDateTime"]))
        if len(calls) == 1:
            return {"Data": [{"ActivityId": "a1"}, {"ActivityId": "a2"}]}
        return {"Data": [{"ActivityId": f"leaf-{len(calls)}"}]}

    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    with patch.object(c._api, "request", side_effect=_fake_request):
        ranged = c.get_order_activities_range(from_datetime=t0, to_datetime=t1, page_size=2, slice_minutes=45)
    assert len(calls) == 3
    assert len(ranged) == 2


def test_close_force_open_with_recovery_respects_clear_and_fifo_guards() -> None:
    c = _client()
    err = OpenAPIError(400, "BadRequest", '{"ErrorCode":"OrderRelatedPositionIsClosed"}')

    # 1) clear_force_open_disallowed by default
    target_clear = {
        "position_id": "P-1",
        "uic": 42,
        "asset_type": "FxSpot",
        "amount": 1000.0,
        "buy_sell": "Buy",
        "is_force_open": True,
        "clear_force_open_remainder": True,
    }
    with (
        patch.object(c, "close_force_open_market", side_effect=err),
        patch.object(c, "resolve_force_open_close_target", return_value=target_clear),
    ):
        blocked = c.close_force_open_with_recovery(
            position_id="P-1",
            asset_type="FxSpot",
            uic=42,
            amount=1000,
            buy_sell="Sell",
        )
    assert blocked["status"] == "remainder_blocked"
    assert blocked["reason"] == "clear_force_open_disallowed"

    # 2) allow_clear_force_open=True runs clear_force_open
    with (
        patch.object(c, "close_force_open_market", side_effect=err),
        patch.object(c, "resolve_force_open_close_target", return_value=target_clear),
        patch.object(c, "close_clear_force_open_market", return_value={"OrderId": "CLR-1"}) as clr_mock,
    ):
        placed = c.close_force_open_with_recovery(
            position_id="P-1",
            asset_type="FxSpot",
            uic=42,
            amount=1000,
            buy_sell="Sell",
            allow_clear_force_open=True,
        )
    assert placed["status"] == "remainder_placed"
    assert placed["close_mode"] == "clear_force_open"
    assert placed["order_id"] == "CLR-1"
    clr_mock.assert_called_once()

    # 3) already_closed when no remainder target
    with (
        patch.object(c, "close_force_open_market", side_effect=err),
        patch.object(c, "resolve_force_open_close_target", return_value=None),
    ):
        done = c.close_force_open_with_recovery(
            position_id="P-1",
            asset_type="FxSpot",
            uic=42,
            amount=1000,
            buy_sell="Sell",
        )
    assert done["status"] == "already_closed"
