# Rate limiting (HTTP 429)

Saxo OpenAPI returns rate-limit state on **every** response via headers:

- `X-RateLimit-{Dimension}-Remaining`
- `X-RateLimit-{Dimension}-Reset` (seconds until the bucket refills)

Common dimensions include **AppDay**, **Session**, and **SessionOrders**. The gateway may add others; the client parses any `X-RateLimit-*` pair dynamically.

Implementation: `saxo_api_client.rate_limit` (policy + `RateLimiter`). `API.__request` applies it automatically.

---

## Two layers

| Layer | When | Behavior |
|-------|------|----------|
| **Proactive** | Before each HTTP call | If `Remaining` is at or below a per-dimension threshold **and** `Reset > 0`, sleep for `Reset` seconds (or add 1s when Session is merely “low”). |
| **Reactive (429)** | After HTTP 429 | Parse headers, pick the limiting dimension (URL heuristics for `/trade/` and `/orders`), sleep, retry — up to **`max_429_retries`** (default **5**). |

Defaults and tuning: `RateLimitPolicy` in `rate_limit.py`.

### 429 wait rules (summary)

- `Reset == 0` → wait **2s** (immediate rollover).
- `Reset ≤ 10` → wait **Reset + 1s** margin.
- **AppDay** with very long `Reset` (> 5 min) → cap wait at **60s** per retry (avoid blocking for hours on a single retry).
- Missing headers → **60s** default.

---

## `retry_on_rate_limit=False`

`API.request(..., retry_on_rate_limit=False)` **does not sleep or retry** on 429. The response is returned to the error path and raises `OpenAPIError(429, ...)`.

Use this for **latency-sensitive, slice-sized** work (e.g., ENS order fill lookup in a trading engine) where a 30–60s block would stall the loop. Those call sites may apply their own short cooldown.

---

## Custom policy

```python
from saxo_api_client.client import API
from saxo_api_client.rate_limit import RateLimitPolicy, RateLimiter

policy = RateLimitPolicy(max_429_retries=8)
api = API(access_token="...", environment="simulation")
api.rate_limiter = RateLimiter(policy)
```

Share one `RateLimiter` across multiple `API` instances if you run parallel workers against the same app credentials.

---

## Operations

- Watch logs: `Rate limit proactive wait`, `Rate limit exceeded (429)`.
- Persistent 429 after max retries → reduce call frequency, widen proactive thresholds, or split read vs write lanes.
- **Application integrators** (trading engines / daemons): pair this L1 policy with application-level hot-path rules — e.g., pass `retry_on_rate_limit=False` on slice-sensitive polling (`get_open_orders`, `get_order_details`, `get_order_activities`) and enforce a short local cooldown on `OpenAPIError(429)` so a single poll cannot stall the execution loop.
