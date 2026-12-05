# WebSocket ストリーミングワークフロー

この例では、`SaxoClient` で価格購読を作成し、`SaxoWebSocketRunner` でリアルタイム価格を受信する方法を示します。

## 前提条件

- 有効なアクセストークン
- `saxo_api_client` ライブラリ（`websockets` は標準依存に含まれます）

## コード例

```python
import asyncio
import json
import os
from saxo_api_client.contrib.client import SaxoClient
from saxo_api_client.contrib.ws import SaxoWebSocketRunner

TOKEN = os.environ["SAXO_ACCESS_TOKEN"]
CONTEXT_ID = "MyApp_Context_001"
REF_ID = "PRICE_21_FxSpot"

async def main() -> None:
    client = SaxoClient(access_token=TOKEN, environment="simulation")

    # 1. REST API で価格購読を登録（例: EURUSD Uic=21）
    client.add_price_subscription(
        context_id=CONTEXT_ID,
        reference_id=REF_ID,
        uic=21,
        asset_type="FxSpot",
    )

    # 2. SaxoWebSocketRunner で接続・デコード・受信
    def on_message(msg: dict) -> None:
        if msg.get("refid") == REF_ID:
            print(f"Price Update: {json.dumps(msg.get('msg'), indent=2)}")

    runner = SaxoWebSocketRunner(
        ws_base_url="wss://sim-streaming.saxobank.com/sim",
        context_id=CONTEXT_ID,
        token_provider=lambda: client.access_token,
        on_message=on_message,
    )
    await runner.listen_once(timeout_seconds=30.0)

    client.remove_price_subscription(context_id=CONTEXT_ID, reference_id=REF_ID)

if __name__ == "__main__":
    asyncio.run(main())
```

## ポイント

1. **購読管理と受信の分離**: 購読登録・削除は `SaxoClient`（REST）、フレーム受信・デコード・再接続は `SaxoWebSocketRunner`（WS）が担当します。
2. **ポートフォリオ／残高投影**: 建玉・注文・残高の差分投影には `SaxoClient.subscribe_positions` / `subscribe_orders` / `subscribe_balances` と `ProjectedBook` / `ProjectedBalances`（`saxo_api_client.contrib.ws`）を組み合わせてください。詳細は [docs/contrib/websocket.md](../contrib/websocket.md) を参照してください。
