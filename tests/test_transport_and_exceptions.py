"""Tests for HTTP transport hardening, error classifiers, and response helpers."""

from __future__ import annotations

from typing import Any

import pytest
import requests

from saxo_api_client import API
from saxo_api_client.client import DEFAULT_HTTP_TIMEOUT, IdleResettingSession
from saxo_api_client.contrib.client import normalize_infoprice_rows
from saxo_api_client.exceptions import (
    OpenAPIError,
    extract_order_id_from_response,
    is_illegal_instrument_error,
    is_not_tradeable_message,
    is_order_not_found_error,
    is_position_already_closed_error,
    is_position_not_closeable_message,
    is_wrong_side_of_market_message,
)


class _Adapter(requests.adapters.HTTPAdapter):
    def __init__(self, outcome: Exception | None = None) -> None:
        super().__init__()
        self.closed = 0
        self.timeouts: list[Any] = []
        self.outcome = outcome

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        self.timeouts.append(kwargs.get("timeout"))
        if self.outcome is not None:
            raise self.outcome
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"{}"
        resp.request = request
        return resp

    def close(self) -> None:
        self.closed += 1


def test_api_uses_idle_resetting_session_and_default_timeout() -> None:
    api = API(access_token="tok-1")
    assert isinstance(api.client, IdleResettingSession)
    assert api.request_params["timeout"] == DEFAULT_HTTP_TIMEOUT


def test_api_preserves_explicit_timeout() -> None:
    api = API(access_token="tok-1", request_params={"timeout": 5.0})
    assert api.request_params["timeout"] == 5.0


def test_idle_resetting_session_injects_timeout_and_resets_after_idle() -> None:
    clock = [0.0]
    adapter = _Adapter()
    session = IdleResettingSession(idle_reset_s=90.0, default_timeout=(3.0, 12.0), clock=lambda: clock[0])
    session.mount("https://", adapter)
    session.get("https://example.invalid/x")
    assert adapter.timeouts[-1] == (3.0, 12.0)
    clock[0] = 30.0
    session.get("https://example.invalid/x")
    assert session.reset_count == 0
    clock[0] = 150.0
    session.get("https://example.invalid/x")
    assert session.reset_count == 1
    assert adapter.closed >= 1


def test_idle_resetting_session_resets_on_transport_error() -> None:
    adapter = _Adapter(outcome=requests.ReadTimeout("timed out"))
    session = IdleResettingSession(idle_reset_s=90.0, clock=lambda: 0.0)
    session.mount("https://", adapter)
    with pytest.raises(requests.ReadTimeout):
        session.get("https://example.invalid/x")
    assert session.reset_count == 1


def test_error_classifiers_and_order_id_extractor() -> None:
    assert is_order_not_found_error(OpenAPIError(404, "NotFound", '{"ErrorCode":"OrderNotFound"}')) is True
    assert is_order_not_found_error(OpenAPIError(400, "BadRequest", "OrderNotFound")) is False

    assert is_position_already_closed_error(OpenAPIError(400, "BadRequest", "OrderRelatedPositionIsClosed")) == (
        True,
        "OrderRelatedPositionIsClosed",
    )
    assert is_position_already_closed_error(OpenAPIError(404, "NotFound", "PositionNotFound")) == (
        True,
        "PositionNotFound",
    )
    assert is_position_already_closed_error(ValueError("position_id=1 not found among open positions")) == (
        True,
        "not_found_among_open_positions",
    )
    assert is_position_already_closed_error(OpenAPIError(400, "BadRequest", "OnWrongSideOfMarket")) == (False, "")

    assert is_illegal_instrument_error(OpenAPIError(404, "NotFound", "IllegalInstrumentId")) is True
    assert is_wrong_side_of_market_message("OnWrongSideOfMarket") is True
    assert is_position_not_closeable_message("CanBeClosed: false") is True
    assert is_not_tradeable_message("NoAccess") is True

    assert extract_order_id_from_response({"OrderId": "123"}) == "123"
    assert extract_order_id_from_response({"Orders": [{"OrderId": "456"}]}) == "456"
    assert extract_order_id_from_response({}) == ""


def test_normalize_infoprice_rows_shapes() -> None:
    assert normalize_infoprice_rows({"Data": [{"Uic": 1}]}) == [{"Uic": 1}]
    assert normalize_infoprice_rows({"Uic": 2, "Quote": {"Bid": 1.0}}) == [{"Uic": 2, "Quote": {"Bid": 1.0}}]
    assert normalize_infoprice_rows([{"Uic": 3}]) == [{"Uic": 3}]
    assert normalize_infoprice_rows({}) == []
