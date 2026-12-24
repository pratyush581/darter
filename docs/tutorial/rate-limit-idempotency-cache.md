# Rate limiting, idempotency, caching (kernel)

Three production primitives live in `darter.kernel`. Rate-limit and
idempotency stores are sharded Rust when the wheel is installed, with a
pure-Python fallback (`backend="auto"` default; `backend="rust"` fails
loudly if the wheel is missing, `backend="python"` forces the fallback).
**Cache is the exception:** `cache()` defaults to the Python backend
even when Rust is available — pass `backend="rust"` explicitly (values
are pickled).

**Per-worker honesty first:** every store here lives in one worker
process. With `workers=N` the effective rate limit is N × the
configured limit, an idempotency key landing on a different worker
re-executes, and caches are per-worker. For a hard global guarantee,
pass a shared `store=` (Redis/database) to the rate-limit and
idempotency middleware implementing the same protocol
(`try_acquire(key, cost)`, `begin/complete/abort`) with atomic
operations on that side. **Cache has no `store=`** — it is always
per-worker.

## Token-bucket rate limiting

```python
import darter
from darter.kernel import TokenBucketMiddleware, api_key_key

app = darter.App()
app.add_middleware(TokenBucketMiddleware(
    100, window=60,            # 100/min sustained …
    burst=150,                 # … bursting to 150
    key=api_key_key(),         # per API key (hashed), IP fallback
))

@app.get("/items")
async def items(request):
    return {"items": []}
```

Allowed responses carry `RateLimit-Limit`, `RateLimit-Remaining` and
`RateLimit-Reset` (seconds), plus the `X-RateLimit-*` spellings.
Over-limit requests get a 429 problem-details body with `Retry-After`.
Health/readiness paths bypass by default.

Key extractors: `ip_key()`, `api_key_key()`, `tenant_key()`,
`user_key()`, `header_key("x-…")`, `composite_key(tenant_key(),
user_key())`, or a list tried in order (IP is always the final
fallback). `tenant_key()` reads `request.state["tenant_id"]` (set by
tenancy middleware), then a header. **`user_key()` does not read
darter auth state** — it looks for `request.state["user_id"]` (a
string), then the spoofable `x-user-id` header. With `darter.auth`,
use a custom extractor:
`key=lambda r: f"user:{r.state['auth'].sub}"`. Trust identity
headers only behind a gateway that sets/strips them; pass
`header=None` to disable header trust. `cost=` (int or `request -> float`) charges
expensive routes more. Buckets are bounded (`max_keys=10_000`): key
churn evicts idle/full buckets first, then oldest-seen, so spoofed
keys cannot grow memory without limit.

The limiter is also usable directly:

```python
from darter.kernel import TokenBucketRateLimiter

limiter = TokenBucketRateLimiter(10, window=60)
decision = limiter.try_acquire("tenant:acme")
assert decision.allowed and decision.remaining == 9
print(limiter.metrics())  # allowed / rejected / evicted / keys
```

## Idempotency keys

```python
from darter.kernel import IdempotencyMiddleware

app.add_middleware(IdempotencyMiddleware(ttl=86_400, required=False))

@app.post("/pay")
async def pay(request):
    return darter.Response.json({"charged": True}, status=201)
```

A client sends `Idempotency-Key: <unique-per-operation>` on a mutating
request (POST/PUT/PATCH/DELETE). The first request executes; its
response is stored for `ttl` seconds. A retry with the same key and
the same fingerprint (method + path + query + content-type + body
hash) replays the stored response with `Idempotency-Replayed: true`
instead of charging twice. The rules:

- Same key, **different** fingerprint → **422**.
- Same key while the first request is still running → single-flight:
  wait up to `wait_timeout` (default 5 s) for the stored response, or
  **409** immediately with `in_flight="conflict"`.
- Handler exceptions, 5xx, streaming and oversize
  (`max_body_bytes`, default 1 MiB) responses are **not** stored —
  the claim is released and a retry re-executes.
- Keys are scoped per client (API key / tenant / user / IP), so one
  client cannot replay or probe another's keys.
- `required=True` rejects mutating requests without a key (400).
- The store is bounded (`max_entries=10_000`, TTL + oldest-first
  eviction; in-flight claims expire after `in_flight_ttl`).

## Response / value caching

```python
from darter.kernel import cache

@app.get("/report")
@cache(ttl=60, swr=30, vary=("accept-language",))
async def report(request):
    return {"expensive": "result"}
```

Handler mode (first argument is the request): keyed by method + path +
query + `vary` header values, GET/HEAD only, 200 non-streaming
responses only. Hits return a copy with `X-Cache: HIT|MISS|STALE`,
`Age`, and `Cache-Control: private, max-age=…`. **The key does not
include auth or cookies** unless you `vary` on them or pass `key=` —
caching a per-user handler without that leaks across users.

Function mode works for any sync or async callable, keyed by
arguments (or `key(*args, **kwargs)`):

```python
@cache(ttl=300, max_entries=512)
async def exchange_rate(pair: str) -> float:
    ...

print(exchange_rate.cache_info())   # hits/misses/evicted/entries/…
exchange_rate.cache_clear()
```

Both modes are bounded LRU with **single-flight** (concurrent callers
share one execution and its result; exceptions are never cached) and
optional **stale-while-revalidate** (`swr=` seconds: serve stale
immediately, refresh once in the background, keep stale on refresh
failure).

## Overhead

`python benchmarks/kernel_overhead.py` measures per-call cost of each
primitive on both backends. The store checks are sub-microsecond to a
few microseconds; the middleware header handling dominates. Numbers
from the run that shipped this page are in the commit/PR description —
re-run on your box before quoting them.
