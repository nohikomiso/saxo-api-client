# Contrib WebSocket

`saxo_api_client.contrib.ws` モジュールは、Saxo Bank OpenAPI の WebSocket ストリーミング向けの汎用コンポーネントを提供します。

## 概要

- `decode_ws_msg(raw)`: Saxo バイナリフレームを `{"refid", "msgId", "msg"}` へデコード
- `build_ws_connect_url(ws_base_url, context_id, message_id=...)`: `sim` / `live` URL を重複なく組み立て
- `deep_merge_saxo_delta(base, patch)` / `extract_snapshot_rows` / `extract_balance_snapshot`: 差分マージ（`null` キー削除）とスナップショット抽出
- `ProjectedBook` / `ProjectedBalances` / `apply_stream_payload` / `apply_balances_stream_payload` / `handle_control_message`: `__meta_deleted` や `_resetsubscriptions` に対応したインメモリ投影状態機械
- `SaxoWebSocketRunner`: 非同期再接続ループ（`run`）および時間窓受信（`listen_once`）を提供する汎用ランナー

## インポート

```python
from saxo_api_client.contrib.ws import (
    ProjectedBalances,
    ProjectedBook,
    SaxoWebSocketRunner,
    apply_stream_payload,
    build_ws_connect_url,
    decode_ws_msg,
)
```

## 使用例（`SaxoClient` 購読 ＋ `SaxoWebSocketRunner` ＋ `ProjectedBook`）

```python
import asyncio
from saxo_api_client.contrib.client import SaxoClient
from saxo_api_client.contrib.ws import (
    ProjectedBook,
    SaxoWebSocketRunner,
    apply_stream_payload,
    extract_snapshot_rows,
)

async def main() -> None:
    client = SaxoClient.from_token_file("saxo_token.json")
    context_id = "ctx-portfolio-1"
    book = ProjectedBook()

    pos_sub = client.subscribe_positions(context_id=context_id, reference_id="POS_MAIN")
    ord_sub = client.subscribe_orders(context_id=context_id, reference_id="ORD_MAIN")
    book.apply_snapshot_positions(extract_snapshot_rows(pos_sub))
    book.apply_snapshot_orders(extract_snapshot_rows(ord_sub))

    runner = SaxoWebSocketRunner(
        ws_base_url="wss://sim-streaming.saxobank.com/sim",
        context_id=context_id,
        token_provider=lambda: client.access_token,
        on_message=lambda msg: apply_stream_payload(
            book,
            str(msg.get("refid") or ""),
            msg.get("msg"),
            positions_ref="POS_MAIN",
            orders_ref="ORD_MAIN",
        ),
    )
    await runner.listen_once(timeout_seconds=10.0)

asyncio.run(main())
```
