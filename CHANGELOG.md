# Changelog

## 1.4.0 — 2026-12-05

### Added

- **HTTP resilience (`saxo_api_client.client`)**: `IdleResettingSession` (drops pooled adapters after idle timeout or transport errors) and finite default `(10.0, 30.0)` request timeouts on `API` (`timeout` / `idle_reset_seconds` options; explicit `request_params["timeout"]` still honored).
- **Rate limit module (`saxo_api_client.rate_limit`)**: `RateLimitPolicy`, `RateLimiter`, `compute_429_wait`, `retry_on_rate_limit=False` opt-out on `API.request` and hot-path `SaxoClient` methods.
- **Error & response helpers (`saxo_api_client.exceptions`, `contrib.client`)**: `is_order_not_found_error`, `is_position_already_closed_error`, `is_illegal_instrument_error`, `is_wrong_side_of_market_message`, `is_position_not_closeable_message`, `is_not_tradeable_message`, `extract_order_id_from_response`, and `normalize_infoprice_rows`.
- **Expanded `SaxoClient` facade**:
  - Public `.api` property, `access_token`, `environment`, `update_access_token`, `get_token_info`, `reauthorize_streaming_context`, `reauthorize_streaming_context_with_status`.
  - `change_order`, `close_force_open_with_recovery` (`strict_lineage=True` default, `allow_clear_force_open=False` / `allow_fifo_fallback=False` safe defaults), `close_clear_force_open_market`.
  - Account-scoped `get_account_balance(account_key=...)`, `get_session_capabilities`, `change_session_capabilities`, `upgrade_trade_level`, `search_instruments`, `iter_price_quotes`.
  - `get_order_details`, `get_order_activities`, `get_order_activities_range` (time-sliced binary bisection for `$skip`-less ENS pagination), `get_closed_positions`.
  - Portfolio/orders/balances WS subscription helpers (`subscribe_positions`, `subscribe_orders`, `subscribe_balances`, `remove_*_subscription`).
- **WebSocket streaming toolkit (`saxo_api_client.contrib.ws`)**: `build_ws_connect_url`, `deep_merge_saxo_delta`, `extract_snapshot_rows`, `extract_balance_snapshot`, `ProjectedBook`, `ProjectedBalances`, `handle_control_message`, `apply_stream_payload`, `apply_balances_stream_payload`, and `SaxoWebSocketRunner`.
- **Auth (`saxo_api_client.auth`)**: Support `DefaultRedirectUrl` and non-localhost `RedirectUrls` in `OpenAPIAppConfig` / `validate_redirect_url`.
- **Agent navigation & docs**: Added `agent_guide` and `facades` sections to `.ai/index.json`, updated `GUIDE.md`, READMEs, `docs/contrib/`, `docs/rate-limiting.md`, `docs/quickstart.md`, and `docs/MIGRATION.md` for PyPI release consistency.

### Fixed

- `resolve_force_open_close_target`: `strict_lineage=True` prevents falling back to unrelated ForceOpen legs; `preferred_buy_sell` guards against opposite-side matches; flags `PartiallyClosed` ghost `RelatedPositionId` remainders for explicit `ClearForceOpen` handling.

## 1.3.0 — 2026-08-07

### Added

- `SaxoClient.get_trading_availability`: TradingSchedule 優先、HTTP 404 時は
  Quote `MarketState` / InstrumentDetails `TradingStatus` にフォールバック
  （CfdOnIndex と CfdOnStock の取り違え等で schedule が無いケース向け）。
- `SaxoClient.from_token_file`: `saxo_token_*.json` からクライアントを構築。
- API 環境（SIM/Live）の自動推論。

### Fixed

- `SaxoClient.get_positions_query` / `get_all_open_orders`: omit 時に `ClientKey` を
  `AccountsMe`（`client_key` プロパティ）から補完。PositionsQuery 400
  (`ClientKey field is required`) の踏み抜きを防止。
- `get_current_session_state`: 現在セッションを時間で判定。schedule 404 時は
  availability フォールバックを利用。
- `tie_account_to_order`: `Orders[]` 子（多段ネスト含む）へ `ManualOrder` / `AccountKey` を再帰伝播。

## 1.2.0 — 2026-07-20

### Breaking

- Removed `MarketCloseOrder`. Use `PositionClose.force_open_market` / `force_open_limit` /
  `force_open_stop` (or `SaxoClient.close_force_open_*`).

### Added

- `PositionOpen` — open-only factories (`market` / `limit` / `stop` / `stop_limit`) with
  mandatory `is_force_open`.
- `PositionClose` — close-only factories (`fifo_*` / `force_open_*` / `clear_force_open_market`).
- `SaxoClient`: `iter_open_positions`, `open_*`, `close_fifo_*`, `close_force_open_*`,
  `flatten_force_open`.
- Agent GUIDE / orders.md purpose decision table (open vs close, FIFO vs ForceOpen).
- MCP pitfalls section on ForceOpen fake flatten.
- CLI: `saxo-api-client --version` (reports package `__version__`).

### Changed

- Low-level `MarketOrder` / `LimitOrder` / `StopOrder` docstrings: prefer PositionOpen;
  forbid using them to close ForceOpen legs.
- Human docs: README (EN/JA), `docs/README.md`, quickstart, MIGRATION, samples README —
  open vs close / PositionOpen·PositionClose guidance.
- `docs/api/` reframed as Python binding index (MCP for OpenAPI params); examples fixed for
  `IsForceOpen` / `PositionOpen`.
- Sample `verify_cycle_trading_full.py`: open via `PositionOpen.market` (ForceOpen) to match
  `PositionClose.force_open_market` close path.

## 1.1.0 — 2026-07-19

### Added

- `SaxoClient.validate_order`, `stop_limit_order`, `stop_if_traded_order`.
- `docs/contrib/client.md` as the Layer 3 FX/Stock/CFD reference.
- **Agent-agnostic guide** shipped in the wheel: `saxo_api_client/agent/GUIDE.md`.
  - CLI: `saxo-api-client agent-guide` / `python -m saxo_api_client.agent`
  - API: `from saxo_api_client.agent import read_guide`
- README “For AI agents” section (EN/JA).
- Related Resources split: **AI → MCP (`mcp-server-saxo-openapi`)**; **humans → Markdown / official docs**.

### Changed

- Docs (EN/JA): Layer 3 documented as `SaxoClient` + `OptionTrader` (removed `SaxoTrader` docs/samples already gone since 1.0.0).
- README installation: prefer PyPI for both pip and uv; Git install is optional.
- Samples `verify_orders_live.py` / `verify_orders_precheck.py` migrated to `SaxoClient`.
- `SaxoClient.place_order` deduplicated and routed through `_execute_order` (AccountKey binding).

### Fixed

- Unit tests updated for required `IsForceOpen` on order builders and `OD.Direction` (not `BuySell`) in OptionTrader assertions.

## 1.0.0 — 2026-07-10

### Changed

- **Package rename:** PyPI `saxo-api-client`, import `saxo_api_client` (formerly `saxo-openapi` / `saxo_openapi` fork).
- **Breaking:** Not compatible with hootnot `saxo-api-client` 0.6.0 on PyPI. See README migration notes.
- `saxo_api_client.py` core module renamed to `client.py` (`from saxo_api_client import API` unchanged).

### Added

- `pyproject.toml` (hatchling) packaging for PyPI distribution.
