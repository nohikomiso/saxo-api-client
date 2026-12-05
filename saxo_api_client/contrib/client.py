from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import saxo_api_client.definitions.orders as OD
import saxo_api_client.endpoints.eventnotificationservices as ens
import saxo_api_client.endpoints.portfolio as pf
import saxo_api_client.endpoints.portfolio.clients as pfc
import saxo_api_client.endpoints.referencedata as rd
import saxo_api_client.endpoints.rootservices as rs
import saxo_api_client.endpoints.trading as tr
from saxo_api_client import API
from saxo_api_client.auth.client import SaxoAuthClient
from saxo_api_client.contrib.orders import (
    LimitOrder,
    MarketOrder,
    PositionClose,
    PositionOpen,
    StopIfTradedOrder,
    StopLimitOrder,
    StopOrder,
)
from saxo_api_client.contrib.orders.helper import tie_account_to_order
from saxo_api_client.contrib.session import account_info
from saxo_api_client.contrib.util.instrument_to_uic import InstrumentToUic
from saxo_api_client.environment import load_token_json, resolve_api_environment
from saxo_api_client.exceptions import (
    OpenAPIError,
    extract_order_id_from_response,
    is_position_already_closed_error,
)

_OPTION_ASSET_TYPES: frozenset[str] = frozenset(
    {
        OD.AssetType.StockOption,
        OD.AssetType.StockIndexOption,
        OD.AssetType.FuturesOption,
        OD.AssetType.CfdIndexOption,
    }
)

_OPTION_ROUTE_MSG = "AssetType={asset_type!r} requires OptionTrader with to_open_close='ToOpen'|'ToClose'. SaxoClient open_*/close_* paths do not support options (IsForceOpen / PositionOpen-Close are for FX/Stock/CFD)."

DEFAULT_POSITION_FIELD_GROUPS: tuple[str, ...] = (
    "PositionBase",
    "PositionView",
    "DisplayAndFormat",
    "Greeks",
    "UnderlyingDisplayAndFormat",
)
DEFAULT_ORDER_FIELD_GROUPS: tuple[str, ...] = ("DisplayAndFormat", "ExchangeInfo")


def normalize_infoprice_rows(body: Any) -> list[dict[str, Any]]:
    """Normalize InfoPrice/InfoPrices responses (list vs Data[] vs single Quote object on Live)."""
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    if not isinstance(body, dict):
        return []
    data = body.get("Data")
    if isinstance(data, list) and data:
        return [row for row in data if isinstance(row, dict)]
    if body.get("Quote") is not None:
        return [body]
    return []


class SaxoClient:
    """
    High-level facade for Saxo Bank OpenAPI (Layer 3).

    Provides one-liner methods for balances, positions, market schedules, and
    orders while hiding endpoint Command classes. Prefer this for FX / Stock /
    CFD trading; use OptionTrader for options.
    """

    def __init__(
        self,
        auth_client: SaxoAuthClient | None = None,
        access_token: str | None = None,
        request_params: dict | None = None,
        environment: str | None = None,
        base_uri: str | None = None,
        *,
        timeout: float | tuple[float, float] | None = None,
        idle_reset_seconds: float | None = None,
    ):
        """Initialize with auth_client, access_token, or :meth:`from_token_file`.

        When ``environment`` is omitted:
        - ``auth_client`` → inferred from ``app_config`` (LIVE / SIM)
        - ``access_token`` + ``base_uri`` → inferred from token metadata
        - ``access_token`` only → **simulation** (see package docs)
        """
        self._api = API(
            access_token=access_token,
            auth_client=auth_client,
            request_params=request_params,
            environment=environment,
            base_uri=base_uri,
            timeout=timeout,
            idle_reset_seconds=idle_reset_seconds,
        )
        self._account_key = None
        self._client_key = None
        self._instrument_cache: dict[str, dict] = {}

    @classmethod
    def from_token_file(
        cls,
        token_file: str | Path,
        *,
        request_params: dict | None = None,
        environment: str | None = None,
        timeout: float | tuple[float, float] | None = None,
        idle_reset_seconds: float | None = None,
    ) -> SaxoClient:
        """Load client from OAuth token JSON (infers live/sim from filename or base_uri)."""
        path = Path(token_file)
        data = load_token_json(path)
        access_token = data.get("access_token")
        if not access_token:
            raise ValueError(f"No access_token in {path}")
        raw_base = data.get("base_uri") or data.get("BaseUri")
        resolved = resolve_api_environment(
            explicit=environment,
            token_file=path,
            token_data=data,
        )
        return cls(
            access_token=access_token,
            environment=resolved,
            base_uri=str(raw_base) if raw_base else None,
            request_params=request_params,
            timeout=timeout,
            idle_reset_seconds=idle_reset_seconds,
        )

    @property
    def api(self) -> API:
        """Read-only access to the underlying :class:`API` transport (for low-level / streaming callers)."""
        return self._api

    @property
    def access_token(self) -> str | None:
        """Current bearer access token held by the underlying API transport."""
        return getattr(self._api, "access_token", None)

    @property
    def environment(self) -> str:
        """Resolved API environment (``simulation`` or ``live``)."""
        return str(self._api.environment)

    def update_access_token(self, new_token: str) -> bool:
        """Update bearer token on the underlying API transport."""
        return bool(self._api.update_access_token(new_token))

    def get_token_info(self) -> dict[str, Any]:
        """Decode and summarize current JWT access token expiry/claims."""
        return dict(self._api.get_token_info())

    def reauthorize_streaming_context(self, context_id: str) -> bool:
        """Reauthorize an active streaming ContextId without disconnecting."""
        return bool(self._api.reauthorize_streaming_context(context_id))

    def reauthorize_streaming_context_with_status(self, context_id: str) -> tuple[bool, int | None]:
        """Reauthorize an active streaming ContextId and return ``(ok, http_status)``."""
        return self._api.reauthorize_streaming_context_with_status(context_id)

    def _request(self, endpoint: Any, *, retry_on_rate_limit: bool = True) -> Any:
        if retry_on_rate_limit:
            return self._api.request(endpoint)
        return self._api.request(endpoint, retry_on_rate_limit=False)

    @property
    def account_key(self) -> str:
        """Get the default AccountKey, fetching it if necessary."""
        if self._account_key is None:
            info = account_info(self._api)
            self._account_key = info.AccountKey
            if self._client_key is None:
                self._client_key = info.ClientKey
        return self._account_key

    @property
    def client_key(self) -> str:
        """Get the default ClientKey, fetching it if necessary."""
        if self._client_key is None:
            info = account_info(self._api)
            self._client_key = info.ClientKey
            if self._account_key is None:
                self._account_key = info.AccountKey
        return self._client_key

    def _resolve_portfolio_keys(
        self,
        client_key: str | None = None,
        account_key: str | None = None,
        *,
        include_account_key: bool = False,
    ) -> dict[str, str]:
        """Fill ClientKey (required by PositionsQuery) from AccountsMe when omitted."""
        resolved: dict[str, str] = {"ClientKey": client_key or self.client_key}
        if include_account_key:
            resolved["AccountKey"] = account_key or self.account_key
        elif account_key:
            resolved["AccountKey"] = account_key
        return resolved

    def _resolve_uic(self, Uic: int | None, Symbol: str | None, AssetType: str) -> int:
        """Resolve Uic from either explicit Uic or by querying the Symbol."""
        if Uic is not None:
            return Uic
        if Symbol is not None:
            spec = {"Instrument": Symbol}
            spec = InstrumentToUic(self._api, self.account_key, spec, assettype=AssetType)
            return spec["Uic"]
        raise ValueError("Either Uic or Symbol must be provided")

    @staticmethod
    def _reject_option_asset_type(asset_type: str) -> None:
        """Fail fast: options need OptionTrader + ToOpenClose, not PositionOpen/Close."""
        if asset_type in _OPTION_ASSET_TYPES:
            raise ValueError(_OPTION_ROUTE_MSG.format(asset_type=asset_type))

    def _execute_order(self, order_spec: dict | Any, validate_only: bool = False) -> dict:
        """Bind account and execute or precheck order."""
        order_spec_with_account = tie_account_to_order(self.account_key, order_spec)
        asset_type = order_spec_with_account.get("AssetType")

        if asset_type in [OD.AssetType.Stock, OD.AssetType.StockOption]:
            order_spec_with_account.pop("IsForceOpen", None)

        r = tr.orders.PrecheckOrder(data=order_spec_with_account) if validate_only else tr.orders.Order(data=order_spec_with_account)

        try:
            return self._api.request(r)
        except OpenAPIError as err:
            content = err.content or ""
            if "OrderRelatedPositionIsClosed" in content:
                hint = " Hint: PositionId is stale after a ForceOpen partial close; re-query with resolve_force_open_close_target (or iter_open_positions) and close the remaining RelatedPositionId / FO leg."
                raise OpenAPIError(err.code, err.reason, content + hint) from err
            raise

    def place_order(self, order_data: dict | Any) -> dict:
        """Place an order from a builder instance or fully constructed dict."""
        return self._execute_order(order_data, validate_only=False)

    # ---------------------------------------------------------
    # Portfolio & Account (Read Operations)
    # ---------------------------------------------------------

    def get_client_details(self) -> dict:
        """Get client details including netting configuration."""
        r = pfc.ClientDetailsMe()
        return self._api.request(r)

    def summarize_client_netting(self) -> dict[str, Any]:
        """Summarize account netting / ForceOpen defaults for logging and preflight.

        Does **not** choose order routes. Explicit ``is_force_open`` / FO
        ``position_id`` / Option ``ToOpenClose`` remain the source of truth.
        Propagates API errors from :meth:`get_client_details`.
        """
        data = self.get_client_details()
        mode = data.get("PositionNettingMode")
        profile = data.get("PositionNettingProfile")
        method = data.get("PositionNettingMethod")
        force_default = data.get("ForceOpenDefaultValue")
        allowed = data.get("AllowedNettingProfiles")

        notes: list[str] = ["Order routes are chosen by position IsForceOpen / AssetType / intent — not by account netting settings alone. Do not auto-pick close_fifo vs close_force_open from this summary."]
        mode_str = str(mode) if mode is not None else ""
        if mode_str == "EndOfDay" or "EndOfDay" in mode_str:
            notes.append("PositionNettingMode is EndOfDay: closed legs may remain visible until EOD batch — do not treat residual visibility as open exposure or close again (zombie positions).")
        if force_default is True:
            notes.append("ForceOpenDefaultValue is True (GUI/omit defaults lean hedge). Always pass explicit is_force_open= on SaxoClient.open_* / builders.")

        return {
            "position_netting_mode": mode,
            "position_netting_profile": profile,
            "position_netting_method": method,
            "force_open_default_value": force_default,
            "allowed_netting_profiles": allowed,
            "notes": notes,
            "raw": data,
        }

    def get_accounts(self) -> dict:
        """Get a list of all accounts."""
        r = pf.accounts.AccountsMe()
        return self._api.request(r)

    def get_account_balance(
        self,
        client_key: str | None = None,
        account_key: str | None = None,
    ) -> dict[str, Any]:
        """Get current balance and margin details (account-scoped when ``account_key`` is set)."""
        if account_key is not None:
            params: dict[str, Any] = {
                "ClientKey": client_key or self.client_key,
                "AccountKey": account_key,
            }
            r_scoped = pf.balances.AccountBalances(params=params)
            body = self._api.request(r_scoped)
            return body if isinstance(body, dict) else {}
        kwargs = {"ClientKey": client_key} if client_key else {}
        r = pf.balances.AccountBalancesMe()
        if kwargs:
            r.params = kwargs
        return self._api.request(r)

    def get_session_capabilities(self) -> dict[str, Any]:
        """Get current session TradeLevel / DataLevel capabilities."""
        r = rs.sessions.GetSessionCapabilities()
        body = self._api.request(r)
        return body if isinstance(body, dict) else {}

    def change_session_capabilities(self, *, trade_level: str) -> None:
        """PATCH session capabilities TradeLevel (e.g. ``FullTradingAndChat``)."""
        r = rs.sessions.ChangeSessionCapabilities(data={"TradeLevel": trade_level})
        self._api.request(r)

    def upgrade_trade_level(
        self,
        target_level: str = "FullTradingAndChat",
        *,
        skip_on_simulation: bool = True,
    ) -> dict[str, Any]:
        """Check session TradeLevel and upgrade when needed (skips simulation by default)."""
        if skip_on_simulation and self.environment != "live":
            return {
                "success": False,
                "skipped": True,
                "reason": "sim_environment",
                "message": f"TradeLevel upgrade skipped for {self.environment}",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        self.change_session_capabilities(trade_level=target_level)
        return {
            "success": True,
            "target_level": target_level,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    def get_positions(
        self,
        client_key: str | None = None,
        field_groups: str = "PositionBase,PositionView,DisplayAndFormat,Greeks,UnderlyingDisplayAndFormat",
    ) -> dict:
        """Get all open net positions with rich default fields for options trading."""
        kwargs: dict[str, Any] = {"FieldGroups": field_groups}
        if client_key:
            kwargs["ClientKey"] = client_key
        r = pf.netpositions.NetPositionsMe(**kwargs)
        return self._api.request(r)

    def get_open_orders(self, *, retry_on_rate_limit: bool = True) -> dict[str, Any]:
        """Get open orders for the logged-in user."""
        r = pf.orders.GetOpenOrdersMe()
        return self._request(r, retry_on_rate_limit=retry_on_rate_limit)

    def get_order_details(
        self,
        order_id: str,
        *,
        retry_on_rate_limit: bool = True,
    ) -> dict[str, Any] | None:
        """Get order details payload row from ``GET /port/v1/orders/{OrderId}/details``."""
        r = pf.orders.OrderDetails(OrderId=str(order_id))
        resp = self._request(r, retry_on_rate_limit=retry_on_rate_limit)
        if not isinstance(resp, dict):
            return None
        data = resp.get("Data")
        if isinstance(data, dict):
            return data
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        return resp

    def get_order_activities(
        self,
        *,
        order_id: str,
        from_datetime: datetime | None = None,
        top: int = 20,
        retry_on_rate_limit: bool = True,
    ) -> list[dict[str, Any]]:
        """Query ENS order activities for a single broker order ID (``SourceOrderId``)."""
        if from_datetime is None:
            from_datetime = datetime.now(UTC) - timedelta(days=7)
        params: dict[str, Any] = {
            "Activities": "Orders",
            "SourceOrderId": str(order_id),
            "FromDateTime": from_datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$top": top,
        }
        req = ens.clientactivities.GetActivities(params=params)
        resp = self._request(req, retry_on_rate_limit=retry_on_rate_limit)
        data = resp.get("Data") or [] if isinstance(resp, dict) else getattr(resp, "Data", None) or []
        rows: list[dict[str, Any]] = []
        for row in data:
            if isinstance(row, dict):
                rows.append(row)
            elif hasattr(row, "model_dump"):
                rows.append(row.model_dump(by_alias=True))
        return rows

    def _fetch_ens_orders_window(
        self,
        *,
        client_key: str,
        from_datetime: datetime,
        to_datetime: datetime,
        page_size: int,
        retry_on_rate_limit: bool,
    ) -> list[dict[str, Any]]:
        if from_datetime >= to_datetime:
            return []
        params: dict[str, Any] = {
            "ClientKey": client_key,
            "FromDateTime": from_datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ToDateTime": to_datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Activities": "Orders",
            "$top": page_size,
        }
        body = self._request(ens.clientactivities.GetActivities(params=params), retry_on_rate_limit=retry_on_rate_limit)
        chunk = body.get("Data") if isinstance(body, dict) else getattr(body, "Data", None) or []
        if not isinstance(chunk, list):
            return []
        normalized: list[dict[str, Any]] = []
        for row in chunk:
            if isinstance(row, dict):
                normalized.append(row)
            elif hasattr(row, "model_dump"):
                normalized.append(row.model_dump(by_alias=True))
        if len(chunk) >= page_size:
            mid = from_datetime + (to_datetime - from_datetime) / 2
            if mid <= from_datetime:
                return normalized
            left = self._fetch_ens_orders_window(
                client_key=client_key,
                from_datetime=from_datetime,
                to_datetime=mid,
                page_size=page_size,
                retry_on_rate_limit=retry_on_rate_limit,
            )
            right = self._fetch_ens_orders_window(
                client_key=client_key,
                from_datetime=mid,
                to_datetime=to_datetime,
                page_size=page_size,
                retry_on_rate_limit=retry_on_rate_limit,
            )
            return left + right
        return normalized

    def get_order_activities_range(
        self,
        *,
        from_datetime: datetime,
        to_datetime: datetime,
        client_key: str | None = None,
        page_size: int = 1000,
        slice_minutes: int = 45,
        retry_on_rate_limit: bool = True,
    ) -> list[dict[str, Any]]:
        """Fetch ENS Orders over ``[from_datetime, to_datetime]`` via time-slicing + bisection.

        ENS ``GetActivities`` does not support ``$skip`` and caps responses at ``$top``.
        """
        resolved_client = client_key or self.client_key
        rows: list[dict[str, Any]] = []
        step = timedelta(minutes=slice_minutes)
        cursor = from_datetime
        while cursor < to_datetime:
            window_end = min(cursor + step, to_datetime)
            rows.extend(
                self._fetch_ens_orders_window(
                    client_key=resolved_client,
                    from_datetime=cursor,
                    to_datetime=window_end,
                    page_size=page_size,
                    retry_on_rate_limit=retry_on_rate_limit,
                )
            )
            cursor = window_end
        return rows

    def get_closed_positions(
        self,
        *,
        from_datetime: datetime,
        to_datetime: datetime,
        client_key: str | None = None,
        account_key: str | None = None,
        top: int = 100,
    ) -> list[dict[str, Any]]:
        """Query ``/port/v1/closedpositions`` over a time window."""
        params: dict[str, Any] = {
            "ClientKey": client_key or self.client_key,
            "AccountKey": account_key or self.account_key,
            "FromDate": from_datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ToDate": to_datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$top": top,
        }
        body = self._api.request(pf.closedpositions.ClosedPositionList(params=params))
        if isinstance(body, list):
            return [r for r in body if isinstance(r, dict)]
        if isinstance(body, dict):
            data = body.get("Data") or []
            return [r for r in data if isinstance(r, dict)]
        return []

    def get_active_orders(
        self,
        client_key: str | None = None,
        status: str = "Working",
        field_groups: str = "DisplayAndFormat,ExchangeInfo",
    ) -> dict:
        """Get a list of active (working) orders with rich default fields."""
        kwargs: dict[str, Any] = {"Status": status, "FieldGroups": field_groups}
        if client_key:
            kwargs["ClientKey"] = client_key
        r = pf.orders.OrdersMe(**kwargs)
        return self._api.request(r)

    def get_positions_query(
        self,
        client_key: str | None = None,
        account_key: str | None = None,
        field_groups: str | list[str] | None = "PositionBase,PositionView,DisplayAndFormat,Greeks,UnderlyingDisplayAndFormat",
    ) -> dict:
        """Query individual positions (not net positions) with rich fields.

        ``ClientKey`` is required by Saxo PositionsQuery. When omitted, it is
        filled from ``AccountsMe`` via :attr:`client_key` (same source as
        :attr:`account_key`).
        """
        kwargs: dict[str, Any] = {
            **self._resolve_portfolio_keys(client_key, account_key),
        }
        if field_groups is not None:
            kwargs["FieldGroups"] = field_groups
        r = pf.positions.PositionsQuery(params=kwargs)
        return self._api.request(r)

    def get_all_open_orders(
        self,
        client_key: str | None = None,
        account_key: str | None = None,
        field_groups: str | list[str] | None = "DisplayAndFormat,ExchangeInfo",
    ) -> dict:
        """Query all open orders across the account.

        ``ClientKey`` defaults from :attr:`client_key` when omitted (same as
        :meth:`get_positions_query`).
        """
        kwargs: dict[str, Any] = {
            **self._resolve_portfolio_keys(client_key, account_key),
        }
        if field_groups is not None:
            kwargs["FieldGroups"] = field_groups
        r = pf.orders.GetAllOpenOrders(params=kwargs)
        return self._api.request(r)

    # ---------------------------------------------------------
    # Market Data & Schedule
    # ---------------------------------------------------------

    def get_instrument_details(
        self,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> dict:
        """Fetch detailed specifications (lot size, tick size, etc) for an instrument."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)

        cache_key = f"{uic_resolved}_{asset_type}"
        if cache_key in self._instrument_cache:
            return self._instrument_cache[cache_key]

        params = {"AccountKey": self.account_key}
        r = rd.instruments.InstrumentDetails(Uic=uic_resolved, AssetType=asset_type, params=params)
        rv = self._api.request(r)
        self._instrument_cache[cache_key] = rv
        return rv

    def get_market_schedule(
        self,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> dict:
        """Fetch trading sessions/schedule for the instrument."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        r = rd.instruments.TradingSchedule(Uic=uic_resolved, AssetType=asset_type)
        return self._api.request(r)

    def get_trading_availability(
        self,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> dict[str, Any]:
        """Gate-friendly tradability snapshot for scripts and research tools.

        Prefer ``TradingSchedule`` current session. When the schedule endpoint
        returns HTTP 404 (common for UIC/AssetType mismatches such as
        ``CfdOnIndex`` vs ``CfdOnStock``), fall back to InfoPrices
        ``MarketState`` and InstrumentDetails ``TradingStatus``.
        """
        from datetime import UTC, datetime

        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        now = datetime.now(UTC)
        current: dict[str, Any] | None = None
        next_auto: dict[str, Any] | None = None
        schedule_source = "TradingSchedule"
        schedule_error: str | None = None
        sessions: list[Any] = []

        try:
            schedule = self.get_market_schedule(asset_type=asset_type, uic=uic_resolved)
            sessions = list(schedule.get("Sessions") or [])
        except OpenAPIError as err:
            if err.code != 404:
                raise
            schedule_error = f"TradingSchedule HTTP {err.code}: {err.reason}"
            schedule_source = "fallback"

        for s in sessions:
            st, en, state = s.get("StartTime"), s.get("EndTime"), s.get("State")
            if not st or not en:
                continue
            start = datetime.fromisoformat(str(st).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(en).replace("Z", "+00:00"))
            if start <= now < end:
                current = {"state": state, "start": st, "end": en}
            if state == "AutomatedTrading" and start > now and next_auto is None:
                next_auto = {"state": state, "start": st, "end": en}

        quote_state = None
        bid = ask = None
        try:
            q = self.get_price_quotes([uic_resolved], asset_type=asset_type)
            row = (q.get("Data") or [{}])[0]
            qq = row.get("Quote") or {}
            quote_state = qq.get("MarketState") or row.get("MarketState")
            bid, ask = qq.get("Bid"), qq.get("Ask")
        except Exception as exc:  # noqa: BLE001 — research gate must degrade
            quote_state = f"quote_error:{exc}"

        trading_status = None
        is_tradable = None
        try:
            details = self.get_instrument_details(asset_type=asset_type, uic=uic_resolved)
            trading_status = details.get("TradingStatus")
            is_tradable = details.get("IsTradable")
        except Exception:  # noqa: BLE001
            pass

        tradable_now = bool(current and current.get("state") == "AutomatedTrading")
        if not tradable_now and (schedule_error or not sessions):
            ms = str(quote_state or "").strip().lower()
            if ms in {"open", "automatedtrading", "tradable"}:
                tradable_now = True
                schedule_source = "fallback_quote"
            elif trading_status == "Tradable" and is_tradable is not False:
                tradable_now = True
                schedule_source = "fallback_instrument_details"

        return {
            "uic": uic_resolved,
            "asset_type": asset_type,
            "schedule_current": current,
            "next_automated": next_auto,
            "quote_state": quote_state,
            "bid": bid,
            "ask": ask,
            "trading_status": trading_status,
            "is_tradable": is_tradable,
            "tradable_now": tradable_now,
            "schedule_source": schedule_source,
            "schedule_error": schedule_error,
        }

    def get_current_session_state(
        self,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> str | None:
        """Return current session state (e.g. AutomatedTrading, Closed)."""
        avail = self.get_trading_availability(asset_type=asset_type, symbol=symbol, uic=uic)
        current = avail.get("schedule_current")
        if isinstance(current, dict) and current.get("state"):
            return str(current["state"])
        if avail.get("tradable_now"):
            return "AutomatedTrading"
        if avail.get("schedule_error"):
            return None
        return "Closed"

    def is_order_accepted(
        self,
        asset_type: str,
        order_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> bool:
        """True when the instrument session is AutomatedTrading."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        state = self.get_current_session_state(asset_type=asset_type, uic=uic_resolved)
        return state == "AutomatedTrading"

    def get_prices(
        self,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
    ) -> dict:
        """Get current Ask/Bid prices for the instrument."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        r = tr.infoprices.InfoPrice(params={"Uic": uic_resolved, "AssetType": asset_type})
        return self._api.request(r)

    def get_price_quotes(self, uics: list[int], asset_type: str = "Stock") -> dict:
        """Get snapshot of current prices (Quote field group)."""
        uic_str = ",".join(map(str, uics))
        params = {"Uics": uic_str, "FieldGroups": "Quote", "AssetType": asset_type}
        r = tr.infoprices.InfoPrices(params=params)
        return self._api.request(r)

    def iter_price_quotes(self, uics: list[int], asset_type: str = "Stock") -> list[dict[str, Any]]:
        """Get normalized quote rows for ``uics`` (handles list vs Data[] vs single Quote)."""
        return normalize_infoprice_rows(self.get_price_quotes(uics, asset_type=asset_type))

    def search_instruments(
        self,
        keywords: str,
        *,
        asset_types: list[str] | str | None = None,
        include_non_tradable: bool | None = None,
    ) -> dict[str, Any]:
        """Search Saxo reference data instruments by keyword."""
        params: dict[str, Any] = {"Keywords": keywords}
        if asset_types is not None:
            params["AssetTypes"] = ",".join(asset_types) if isinstance(asset_types, list) else asset_types
        if include_non_tradable is not None:
            params["IncludeNonTradable"] = include_non_tradable
        r = rd.instruments.Instruments(params=params)
        body = self._api.request(r)
        return body if isinstance(body, dict) else {}

    # ---------------------------------------------------------
    # Order Execution (Write Operations)
    # ---------------------------------------------------------

    def market_order(
        self,
        asset_type: str,
        amount: int | float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Place a Market Order."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = MarketOrder(Uic=uic_resolved, Amount=amount, AssetType=asset_type, **kwargs)
        return self._execute_order(order)

    def limit_order(
        self,
        asset_type: str,
        amount: int | float,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Place a Limit Order."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = LimitOrder(
            Uic=uic_resolved,
            Amount=amount,
            OrderPrice=order_price,
            AssetType=asset_type,
            **kwargs,
        )
        return self._execute_order(order)

    def stop_order(
        self,
        asset_type: str,
        amount: int | float,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Place a Stop Order with smart routing (Stop vs StopIfTraded)."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        details = self.get_instrument_details(asset_type=asset_type, uic=uic_resolved)
        supported_types = details.get("SupportedOrderTypes", [])

        if "Stop" in supported_types:
            order = StopOrder(Uic=uic_resolved, Amount=amount, OrderPrice=order_price, AssetType=asset_type, **kwargs)
        elif "StopIfTraded" in supported_types:
            order = StopIfTradedOrder(
                Uic=uic_resolved,
                Amount=amount,
                OrderPrice=order_price,
                AssetType=asset_type,
                **kwargs,
            )
        else:
            order = StopOrder(Uic=uic_resolved, Amount=amount, OrderPrice=order_price, AssetType=asset_type, **kwargs)

        return self._execute_order(order)

    def stop_limit_order(
        self,
        asset_type: str,
        amount: int | float,
        order_price: float,
        stop_limit_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Place a Stop Limit Order."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = StopLimitOrder(
            Uic=uic_resolved,
            Amount=amount,
            OrderPrice=order_price,
            StopLimitPrice=stop_limit_price,
            AssetType=asset_type,
            **kwargs,
        )
        return self._execute_order(order)

    def stop_if_traded_order(
        self,
        asset_type: str,
        amount: int | float,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Place an explicit StopIfTraded Order."""
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = StopIfTradedOrder(
            Uic=uic_resolved,
            Amount=amount,
            OrderPrice=order_price,
            AssetType=asset_type,
            **kwargs,
        )
        return self._execute_order(order)

    def validate_order(self, order_spec: dict[str, Any] | Any) -> dict:
        """Precheck an order without placing it (PrecheckOrder endpoint)."""
        return self._execute_order(order_spec, validate_only=True)

    def change_order(
        self,
        *,
        order_id: str,
        asset_type: str,
        amount: int | float,
        order_price: float,
        order_type: str = OD.OrderType.Stop,
        order_duration_type: str = OD.OrderDurationType.GoodTillCancel,
        manual_order: bool = True,
        account_key: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Modify an existing working order via ``PATCH /trade/v2/orders``."""
        data: dict[str, Any] = {
            "AccountKey": account_key or self.account_key,
            "OrderId": str(order_id),
            "OrderPrice": order_price,
            "Amount": abs(amount),
            "AssetType": asset_type,
            "OrderType": order_type,
            "OrderDuration": {"DurationType": order_duration_type},
            "ManualOrder": manual_order,
        }
        if extra:
            data.update(extra)
        r = tr.orders.ChangeOrder(data=data)
        resp = self._api.request(r)
        return resp if isinstance(resp, dict) else {}

    def cancel_order(self, order_id: str) -> dict:
        """Cancel an active order by ID."""
        r = tr.orders.CancelOrders(OrderIds=str(order_id), params={"AccountKey": self.account_key})
        return self._api.request(r)

    # ---------------------------------------------------------
    # Position open / close (intent-named; prefer over market_order for FO)
    # ---------------------------------------------------------

    def iter_open_positions(
        self,
        *,
        uic: int | None = None,
        asset_type: str | None = None,
        client_key: str | None = None,
        account_key: str | None = None,
        field_groups: str = "PositionBase,PositionView,DisplayAndFormat",
    ) -> list[dict[str, Any]]:
        """Return normalized open legs from PositionsQuery.

        ``position_id`` is taken from the top-level PositionsQuery item (not
        only PositionBase), matching Saxo SIM responses.
        """
        body = self.get_positions_query(
            client_key=client_key,
            account_key=account_key or self.account_key,
            field_groups=field_groups,
        )
        rows: list[dict[str, Any]] = []
        for item in body.get("Data") or []:
            base = item.get("PositionBase") or {}
            view = item.get("PositionView") or {}
            item_uic = base.get("Uic")
            item_asset = base.get("AssetType")
            if uic is not None and int(item_uic or -1) != int(uic):
                continue
            if asset_type is not None and item_asset != asset_type:
                continue
            position_id = item.get("PositionId") or base.get("PositionId")
            amount = float(base.get("Amount") or 0)
            rows.append(
                {
                    "position_id": str(position_id) if position_id is not None else None,
                    "uic": int(item_uic) if item_uic is not None else None,
                    "asset_type": item_asset,
                    "amount": amount,
                    "buy_sell": OD.Direction.Buy if amount > 0 else OD.Direction.Sell,
                    "is_force_open": bool(base.get("IsForceOpen")),
                    "open_price": base.get("OpenPrice"),
                    "status": base.get("Status"),
                    "related_position_id": (str(base["RelatedPositionId"]) if base.get("RelatedPositionId") is not None else None),
                    "can_be_closed": base.get("CanBeClosed"),
                    "external_reference": base.get("ExternalReference"),
                    "profit_loss": view.get("ProfitLossOnTrade"),
                    "current_price": view.get("CurrentPrice"),
                    "raw": item,
                }
            )
        return rows

    def _require_force_open_position(self, position_id: str) -> dict[str, Any]:
        for row in self.iter_open_positions():
            if row.get("position_id") == str(position_id):
                if not row.get("is_force_open"):
                    raise ValueError(f"position_id={position_id} is not ForceOpen; use close_fifo_* for FIFO/netting closes")
                return row
        raise ValueError(f"position_id={position_id} not found among open positions")

    def resolve_force_open_close_target(
        self,
        *,
        previous_position_id: str,
        uic: int,
        asset_type: str | None = None,
        preferred_buy_sell: str | None = None,
        strict_lineage: bool = False,
        client_key: str | None = None,
        account_key: str | None = None,
    ) -> dict[str, Any] | None:
        """Re-resolve the remaining ForceOpen leg after a partial close.

        Saxo may retire the original ``PositionId`` (PartiallyClosed) and expose
        the remainder via ``RelatedPositionId`` or a new FO row for the same UIC.
        Returns a normalized ``iter_open_positions`` row, or ``None`` if nothing
        remains to close (skip remainder close).
        When ``strict_lineage=True``, only direct lineage matches (same id or
        ``RelatedPositionId``) are returned; unrelated ForceOpen legs on the same
        UIC are never selected.
        """
        prev = str(previous_position_id)
        rows = self.iter_open_positions(
            uic=uic,
            asset_type=asset_type,
            client_key=client_key,
            account_key=account_key,
        )
        by_id = {str(r["position_id"]): r for r in rows if r.get("position_id")}

        def _open_amount(row: dict[str, Any]) -> float:
            return abs(float(row.get("amount") or 0))

        # 1) Same id still has residual size — unless Saxo marked it PartiallyClosed / not closable
        if prev in by_id and _open_amount(by_id[prev]) > 1e-9:
            row = by_id[prev]
            if preferred_buy_sell and row.get("buy_sell") and row.get("buy_sell") != preferred_buy_sell:
                return None
            status = str(row.get("status") or "")
            related = str(row.get("related_position_id") or "").strip()
            can_close = row.get("can_be_closed")
            if related and (status == "PartiallyClosed" or can_close is False):
                if related in by_id and _open_amount(by_id[related]) > 1e-9:
                    return by_id[related]
                # SIM/Japan demo: RelatedPositionId may 404 while residual Amount stays on parent.
                # Use ClearForceOpen market (see close_clear_force_open_market) instead of stale id.
                marked = dict(row)
                marked["clear_force_open_remainder"] = True
                return marked
            return row

        # 2) Follow RelatedPositionId from the previous row (if still listed)
        if prev in by_id:
            related = by_id[prev].get("related_position_id")
            if related and str(related) in by_id and _open_amount(by_id[str(related)]) > 1e-9:
                rel_row = by_id[str(related)]
                if not preferred_buy_sell or not rel_row.get("buy_sell") or rel_row.get("buy_sell") == preferred_buy_sell:
                    return rel_row

        # 3) Rows that list prev as RelatedPositionId (remainder child)
        related_children = [r for r in rows if r.get("related_position_id") == prev and _open_amount(r) > 1e-9 and r.get("is_force_open") and (not preferred_buy_sell or not r.get("buy_sell") or r.get("buy_sell") == preferred_buy_sell)]
        if related_children:
            related_children.sort(key=_open_amount, reverse=True)
            return related_children[0]

        if strict_lineage:
            return None

        # 4) Fallback: remaining FO legs on UIC (optionally same side)
        candidates: list[dict[str, Any]] = []
        for r in rows:
            if str(r.get("position_id")) == prev:
                continue
            if not r.get("is_force_open") or _open_amount(r) <= 1e-9:
                continue
            if preferred_buy_sell and r.get("buy_sell") != preferred_buy_sell:
                continue
            candidates.append(r)
        if not candidates:
            return None
        candidates.sort(key=_open_amount, reverse=True)
        return candidates[0]

    def reduce_force_open_leg(
        self,
        *,
        position_id: str,
        asset_type: str,
        uic: int,
        amount: int | float,
        buy_sell: str,
        close_remainder: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Partial FO close then optionally close the re-resolved remainder.

        After the partial, uses :meth:`resolve_force_open_close_target`. If the
        target is gone, remainder close is skipped (no stale PositionId error).
        """
        self._reject_option_asset_type(asset_type)
        partial = self.close_force_open_market(
            position_id=position_id,
            asset_type=asset_type,
            uic=uic,
            amount=amount,
            buy_sell=buy_sell,
            **kwargs,
        )
        out: dict[str, Any] = {"partial": partial, "remainder": None, "skipped_remainder": False}
        if not close_remainder:
            return out
        # Remaining leg keeps the original position side (opposite of the close order).
        position_side = "Buy" if buy_sell == "Sell" else "Sell"
        target = self.resolve_force_open_close_target(
            previous_position_id=position_id,
            uic=uic,
            asset_type=asset_type,
            preferred_buy_sell=position_side,
        )
        if target is None or abs(float(target.get("amount") or 0)) <= 1e-9:
            out["skipped_remainder"] = True
            return out
        rem_amt = abs(float(target["amount"]))
        rem_side = "Sell" if float(target.get("amount") or 0) > 0 else "Buy"
        if target.get("clear_force_open_remainder"):
            out["remainder"] = self.close_clear_force_open_market(
                asset_type=asset_type,
                uic=uic,
                amount=rem_amt,
                buy_sell=rem_side,
                **kwargs,
            )
        else:
            out["remainder"] = self.close_force_open_market(
                position_id=str(target["position_id"]),
                asset_type=asset_type,
                uic=uic,
                amount=rem_amt,
                buy_sell=rem_side,
                **kwargs,
            )
        return out

    def close_clear_force_open_market(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """ClearForceOpen market close for FO remainder after partial (no PositionId)."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.clear_force_open_market(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            **kwargs,
        )
        return self._execute_order(order)

    def open_market(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        is_force_open: bool,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Open a new position (market). ``is_force_open`` is required.

        Not for StockOption / index options — use ``OptionTrader`` with ``to_open_close``.
        """
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionOpen.market(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            is_force_open=is_force_open,
            **kwargs,
        )
        return self._execute_order(order)

    def open_limit(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        is_force_open: bool,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Open a new position (limit). Not for options — use OptionTrader."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionOpen.limit(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            is_force_open=is_force_open,
            **kwargs,
        )
        return self._execute_order(order)

    def open_stop(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        is_force_open: bool,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Open a new position (stop). Not a close. Not for options — use OptionTrader."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionOpen.stop(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            is_force_open=is_force_open,
            **kwargs,
        )
        return self._execute_order(order)

    def open_stop_limit(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        stop_limit_price: float,
        is_force_open: bool,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """Open a new position (stop-limit). Not for options — use OptionTrader."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionOpen.stop_limit(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            stop_limit_price=stop_limit_price,
            is_force_open=is_force_open,
            **kwargs,
        )
        return self._execute_order(order)

    def close_fifo_market(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """FIFO/netting close via opposite market (no PositionId). Not for options."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.fifo_market(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            **kwargs,
        )
        return self._execute_order(order)

    def close_fifo_limit(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """FIFO/netting close via opposite limit. Not for options."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.fifo_limit(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            **kwargs,
        )
        return self._execute_order(order)

    def close_fifo_stop(
        self,
        *,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        **kwargs: Any,
    ) -> dict:
        """FIFO/netting close via opposite stop. Not for options."""
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.fifo_stop(
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            **kwargs,
        )
        return self._execute_order(order)

    def close_force_open_market(
        self,
        *,
        position_id: str,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        symbol: str | None = None,
        uic: int | None = None,
        verify_position: bool = True,
        **kwargs: Any,
    ) -> dict:
        """ForceOpen explicit market close (PositionId + nested Orders). Not for options."""
        self._reject_option_asset_type(asset_type)
        if verify_position:
            self._require_force_open_position(position_id)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.force_open_market(
            position_id=position_id,
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            **kwargs,
        )
        return self._execute_order(order)

    def close_force_open_with_recovery(
        self,
        *,
        position_id: str,
        asset_type: str,
        uic: int,
        amount: int | float,
        buy_sell: str,
        verify_position: bool = True,
        manual_order: bool = True,
        external_reference: str | None = None,
        strict_lineage: bool = True,
        allow_clear_force_open: bool = False,
        allow_fifo_fallback: bool = False,
    ) -> dict[str, Any]:
        """Close a ForceOpen leg and recover if Saxo retired ``position_id`` via partial close.

        Does **not** switch to ``ClearForceOpen`` (which flattens the entire UIC net)
        or ``fifo_market`` unless explicitly opted in via ``allow_clear_force_open`` /
        ``allow_fifo_fallback``.
        """
        self._reject_option_asset_type(asset_type)
        pos_id = str(position_id)
        try:
            resp = self.close_force_open_market(
                position_id=pos_id,
                asset_type=asset_type,
                amount=abs(float(amount)),
                buy_sell=buy_sell,
                uic=uic,
                verify_position=verify_position,
                manual_order=manual_order,
                external_reference=external_reference,
            )
            return {
                "status": "placed",
                "close_mode": "force_open_market",
                "order_id": extract_order_id_from_response(resp),
                "position_id": pos_id,
                "raw": resp,
            }
        except (ValueError, OpenAPIError) as exc:
            is_closed, close_reason = is_position_already_closed_error(exc)
            if not is_closed:
                raise

        expected_pos_side = OD.Direction.Buy if buy_sell == OD.Direction.Sell else OD.Direction.Sell
        target = self.resolve_force_open_close_target(
            previous_position_id=pos_id,
            uic=uic,
            asset_type=asset_type,
            preferred_buy_sell=expected_pos_side,
            strict_lineage=strict_lineage,
        )
        if not isinstance(target, dict) or abs(float(target.get("amount") or 0)) <= 1e-9:
            return {
                "status": "already_closed",
                "position_id": pos_id,
                "reason": close_reason,
            }

        target_side = str(target.get("buy_sell") or "").strip()
        if not target_side:
            target_side = OD.Direction.Buy if float(target.get("amount") or 0) > 0 else OD.Direction.Sell
        if target_side in (OD.Direction.Buy, OD.Direction.Sell) and target_side != expected_pos_side:
            return {
                "status": "already_closed",
                "position_id": pos_id,
                "reason": "remainder_side_mismatch",
            }

        rem_id = str(target.get("position_id") or "")
        rem_avail = abs(float(target.get("amount") or 0))
        rem_qty = min(abs(float(amount)), rem_avail)
        if rem_qty <= 1e-9:
            return {
                "status": "already_closed",
                "position_id": pos_id,
                "reason": "remainder_zero",
            }

        use_clear = bool(target.get("clear_force_open_remainder"))
        is_target_fo = bool(target.get("is_force_open", True))

        if use_clear and not allow_clear_force_open:
            return {
                "status": "remainder_blocked",
                "reason": "clear_force_open_disallowed",
                "position_id": rem_id or pos_id,
                "original_position_id": pos_id,
                "target": target,
            }
        if not use_clear and not is_target_fo and not allow_fifo_fallback:
            return {
                "status": "remainder_blocked",
                "reason": "fifo_fallback_disallowed",
                "position_id": rem_id or pos_id,
                "original_position_id": pos_id,
                "target": target,
            }

        try:
            if use_clear:
                rem_resp = self.close_clear_force_open_market(
                    asset_type=asset_type,
                    uic=uic,
                    amount=rem_qty,
                    buy_sell=buy_sell,
                    manual_order=manual_order,
                    external_reference=external_reference,
                )
                mode = "clear_force_open"
            elif not is_target_fo:
                rem_resp = self.close_fifo_market(
                    asset_type=asset_type,
                    uic=uic,
                    amount=rem_qty,
                    buy_sell=buy_sell,
                    manual_order=manual_order,
                    external_reference=external_reference,
                )
                mode = "fifo_market"
            else:
                rem_resp = self.close_force_open_market(
                    position_id=rem_id,
                    asset_type=asset_type,
                    amount=rem_qty,
                    buy_sell=buy_sell,
                    uic=uic,
                    verify_position=False,
                    manual_order=manual_order,
                    external_reference=external_reference,
                )
                mode = "force_open_market"
        except (ValueError, OpenAPIError) as rem_exc:
            rem_closed, rem_reason = is_position_already_closed_error(rem_exc)
            if rem_closed:
                return {
                    "status": "already_closed",
                    "position_id": pos_id,
                    "reason": rem_reason,
                }
            raise

        return {
            "status": "remainder_placed",
            "close_mode": mode,
            "order_id": extract_order_id_from_response(rem_resp),
            "position_id": rem_id or pos_id,
            "original_position_id": pos_id,
            "raw": rem_resp,
        }

    def close_force_open_limit(
        self,
        *,
        position_id: str,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        verify_position: bool = True,
        **kwargs: Any,
    ) -> dict:
        """ForceOpen explicit limit close. Not for options."""
        self._reject_option_asset_type(asset_type)
        if verify_position:
            self._require_force_open_position(position_id)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.force_open_limit(
            position_id=position_id,
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            **kwargs,
        )
        return self._execute_order(order)

    def close_force_open_stop(
        self,
        *,
        position_id: str,
        asset_type: str,
        amount: int | float,
        buy_sell: str,
        order_price: float,
        symbol: str | None = None,
        uic: int | None = None,
        verify_position: bool = True,
        **kwargs: Any,
    ) -> dict:
        """ForceOpen explicit stop close (requires correct market side). Not for options."""
        self._reject_option_asset_type(asset_type)
        if verify_position:
            self._require_force_open_position(position_id)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        order = PositionClose.force_open_stop(
            position_id=position_id,
            uic=uic_resolved,
            amount=amount,
            asset_type=asset_type,
            buy_sell=buy_sell,
            order_price=order_price,
            **kwargs,
        )
        return self._execute_order(order)

    def flatten_force_open(
        self,
        *,
        asset_type: str,
        symbol: str | None = None,
        uic: int | None = None,
        external_reference: str | None = None,
    ) -> dict[str, Any]:
        """Flatten net exposure for a UIC with ClearForceOpen market. Not for options.

        This closes the **entire UIC net**, including non-ForceOpen FIFO legs.
        One-shot probes must close only the PositionId they opened.
        """
        self._reject_option_asset_type(asset_type)
        uic_resolved = self._resolve_uic(uic, symbol, asset_type)
        net = 0.0
        for row in self.iter_open_positions(uic=uic_resolved, asset_type=asset_type):
            net += float(row.get("amount") or 0)
        if abs(net) < 1e-9:
            return {"ok": True, "skipped": True, "net": 0.0}
        flatten_amt = -net
        buy_sell = OD.Direction.Buy if flatten_amt > 0 else OD.Direction.Sell
        order = PositionClose.clear_force_open_market(
            uic=uic_resolved,
            amount=abs(flatten_amt),
            asset_type=asset_type,
            buy_sell=buy_sell,
            external_reference=external_reference,
        )
        resp = self._execute_order(order)
        return {
            "ok": True,
            "skipped": False,
            "net_before": net,
            "buy_sell": buy_sell,
            "order_id": str(resp.get("OrderId") or ""),
            "raw": resp,
        }

    # ---------------------------------------------------------
    # Streaming & Subscriptions
    # ---------------------------------------------------------

    def add_price_subscription(
        self,
        context_id: str,
        reference_id: str,
        uic: int,
        asset_type: str,
        arguments: dict | None = None,
    ) -> dict:
        """Create a new price subscription."""
        if arguments is None:
            arguments = {"Uic": uic, "AssetType": asset_type}

        data = {
            "ContextId": context_id,
            "ReferenceId": reference_id,
            "Arguments": arguments,
        }
        r = tr.prices.CreatePriceSubscription(data=data)
        return self._api.request(r)

    def remove_price_subscription(self, context_id: str, reference_id: str) -> dict:
        """Remove a specific price subscription."""
        r = tr.prices.PriceSubscriptionRemove(ContextId=context_id, ReferenceId=reference_id)
        return self._api.request(r)

    def remove_all_subscriptions(self, context_id: str) -> dict:
        """Remove all active subscriptions for a context."""
        from saxo_api_client.endpoints.rootservices.subscriptions import RemoveMultipleActiveSubscriptions

        r = RemoveMultipleActiveSubscriptions(ContextId=context_id, params={})
        return self._api.request(r)

    def subscribe_positions(
        self,
        *,
        context_id: str,
        reference_id: str = "POS_MAIN",
        refresh_ms: int = 1000,
        client_key: str | None = None,
        account_key: str | None = None,
        field_groups: list[str] | tuple[str, ...] = DEFAULT_POSITION_FIELD_GROUPS,
        replace_reference_id: str | None = None,
    ) -> dict[str, Any]:
        """Create (or atomically replace) a portfolio positions WS subscription."""
        args: dict[str, Any] = {
            **self._resolve_portfolio_keys(client_key, account_key, include_account_key=True),
            "FieldGroups": list(field_groups),
        }
        data: dict[str, Any] = {
            "ContextId": context_id,
            "ReferenceId": reference_id,
            "RefreshRate": refresh_ms,
            "Format": "application/json",
            "Arguments": args,
        }
        if replace_reference_id:
            data["ReplaceReferenceId"] = replace_reference_id
        r = pf.positions.PositionListSubscription(data=data)
        resp = self._api.request(r)
        return resp if isinstance(resp, dict) else {}

    def remove_positions_subscription(self, context_id: str, reference_id: str) -> dict[str, Any] | None:
        """Remove a portfolio positions WS subscription."""
        r = pf.positions.PositionSubscriptionRemove(ContextId=context_id, ReferenceId=reference_id)
        return self._api.request(r)

    def subscribe_orders(
        self,
        *,
        context_id: str,
        reference_id: str = "ORD_MAIN",
        refresh_ms: int = 1000,
        client_key: str | None = None,
        account_key: str | None = None,
        field_groups: list[str] | tuple[str, ...] = DEFAULT_ORDER_FIELD_GROUPS,
        replace_reference_id: str | None = None,
    ) -> dict[str, Any]:
        """Create (or atomically replace) a portfolio open-orders WS subscription."""
        args: dict[str, Any] = {
            **self._resolve_portfolio_keys(client_key, account_key, include_account_key=True),
            "FieldGroups": list(field_groups),
        }
        data: dict[str, Any] = {
            "ContextId": context_id,
            "ReferenceId": reference_id,
            "RefreshRate": refresh_ms,
            "Format": "application/json",
            "Arguments": args,
        }
        if replace_reference_id:
            data["ReplaceReferenceId"] = replace_reference_id
        r = pf.orders.CreateOpenOrdersSubscription(data=data)
        resp = self._api.request(r)
        return resp if isinstance(resp, dict) else {}

    def remove_orders_subscription(self, context_id: str, reference_id: str) -> dict[str, Any] | None:
        """Remove a portfolio open-orders WS subscription."""
        r = pf.orders.RemoveOpenOrderSubscription(ContextId=context_id, ReferenceId=reference_id)
        return self._api.request(r)

    def subscribe_balances(
        self,
        *,
        context_id: str,
        reference_id: str = "BAL_MAIN",
        refresh_ms: int = 1000,
        client_key: str | None = None,
        account_key: str | None = None,
        replace_reference_id: str | None = None,
    ) -> dict[str, Any]:
        """Create (or atomically replace) an account balances WS subscription."""
        data: dict[str, Any] = {
            "ContextId": context_id,
            "ReferenceId": reference_id,
            "RefreshRate": refresh_ms,
            "Format": "application/json",
            "Arguments": self._resolve_portfolio_keys(client_key, account_key, include_account_key=True),
        }
        if replace_reference_id:
            data["ReplaceReferenceId"] = replace_reference_id
        r = pf.balances.BalanceSubscriptionCreate(data=data)
        resp = self._api.request(r)
        return resp if isinstance(resp, dict) else {}

    def remove_balances_subscription(self, context_id: str, reference_id: str) -> dict[str, Any] | None:
        """Remove a portfolio balances WS subscription (accepts 200/201/202/204 responses)."""
        r = pf.balances.BalanceSubscriptionRemoveById(ContextId=context_id, ReferenceId=reference_id)
        try:
            return self._api.request(r)
        except OpenAPIError as exc:
            if exc.code in (200, 201, 202, 204):
                return None
            raise
