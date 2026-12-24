# Pagination, durable jobs, webhooks, and storage

Four "real app" building blocks, all stdlib-only (no new dependencies):

| I want to… | Module | One-liner |
|---|---|---|
| Page through a list/table without skipping or repeating rows | `darter.pagination` | Signed cursor (keyset) pagination |
| Run work later, and not lose it on deploy/crash | `darter.jobs` | SQLite-backed durable queue + worker |
| Notify another service, provably from me, with retries | `darter.webhooks` | HMAC-signed deliveries + dead-letter log |
| Save files locally in dev, in S3 in prod | `darter.storage` | One async API, presigned URLs both sides |

!!! tip "Imports"
    Main names are top-level (`darter.JobQueue`, `darter.LocalStorage`,
    `darter.page`, …) and also importable from their submodules
    (`from darter.jobs import JobQueue`). Submodule-only:
    `darter.webhooks.sign`/`verify`, `darter.pagination.openapi_params`,
    `darter.jobs.backoff_delay`. Secrets in examples are placeholders:
    load real ones from config/environment, never commit them.

## 1. Cursor pagination

Offset paging (`LIMIT 20 OFFSET 40`) drifts: insert a row while
someone pages and they see a row twice (or never). A **cursor**
remembers the sort-key of the last row seen, so the next page is
"rows after this key" — stable under inserts, and fast at any depth.

The one rule: **sort by a stable, unique order**. `created_at` alone
ties; `(created_at, id)` does not. Always end the ordering with a
unique column.

```python
from darter.pagination import CursorCodec, page

codec = CursorCodec(secret="change-me-at-least-16-chars")
users = [{"id": i, "name": f"user-{i}"} for i in range(1, 8)]

first = page(users, limit=3, key="id", codec=codec)
print([u["id"] for u in first.items])          # [1, 2, 3]
second = page(users, cursor=first.next_cursor, limit=3,
              key="id", codec=codec)
print([u["id"] for u in second.items])         # [4, 5, 6]
back = page(users, cursor=second.prev_cursor, limit=3,
            key="id", codec=codec)
print([u["id"] for u in back.items])           # [1, 2, 3]
print(first.to_dict())  # {items, limit, next_cursor, prev_cursor, ...}
```

Cursors are opaque and HMAC-signed: clients can pass one back but
cannot forge one. A tampered/expired cursor raises `InvalidCursor`
(map it to HTTP 400). `limit` is clamped to `[1, 100]` by default, so
`?limit=100000` cannot hurt you.

For SQLite, `sqlite_page` generates the keyset `WHERE` clause for you:

```python
import sqlite3

from darter.pagination import CursorCodec, sqlite_page

conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, grp TEXT)")
conn.executemany("INSERT INTO users VALUES (?, ?)",
                 [(i, "a" if i % 2 else "b") for i in range(1, 21)])

codec = CursorCodec(secret="change-me-at-least-16-chars")
result = sqlite_page(conn, table="users", order_by=["id"], limit=5,
                     where="grp = ?", params=("a",), codec=codec)
print([row["id"] for row in result.items])     # [1, 3, 5, 7, 9]
result = sqlite_page(conn, table="users", order_by=["id"], limit=5,
                     where="grp = ?", params=("a",),
                     cursor=result.next_cursor, codec=codec)
print([row["id"] for row in result.items])     # [11, 13, 15, 17, 19]
```

In a handler, `limit`/`cursor` arrive as query params and appear in
OpenAPI automatically (without min/max bounds). `openapi_params()`
returns parameter dicts with the bounds, but there is no route
`parameters=` option to attach them — they are only for hand-merging
into a schema you serve yourself:

```python
import darter
from darter.pagination import CursorCodec, InvalidCursor, openapi_params, page

app = darter.App()
codec = CursorCodec(secret="change-me-at-least-16-chars")
USERS = [{"id": i} for i in range(1, 101)]
print(openapi_params()[0]["name"])             # "limit"

@app.get("/users")
async def list_users(limit: int = 20, cursor: str | None = None):
    try:
        result = page(USERS, cursor=cursor, limit=limit,
                      key="id", codec=codec)
    except InvalidCursor:
        return 400, {"error": "invalid cursor; restart from page one"}
    return result.to_dict()
```

!!! warning "A cursor is not authorization"
    Signing stops forgery, but you must still scope the query itself
    (per tenant/user) — never let a cursor widen what a caller may see.

## 2. Durable jobs

`app.spawn` / background tasks are in-process: a deploy loses them.
`darter.jobs` stores jobs as rows in SQLite (WAL mode), so they
survive restarts, and workers claim them with a **lease** (visibility
timeout): if a worker dies mid-job, the lease expires and another
worker retries it.

```python
import asyncio

from darter.jobs import JobQueue, JobWorker

queue = JobQueue(":memory:")        # use a file path in real apps
queue.enqueue("send_email", {"to": "a@example.com"},
              idempotency_key="welcome:user-42")
queue.enqueue("send_email", {"to": "a@example.com"},
              idempotency_key="welcome:user-42")   # deduped: same job

worker = JobWorker(queue)

@worker.handler("send_email")
async def send_email(payload):
    print("sending to", payload["to"])

asyncio.run(worker.run_once())      # True; a second call returns False
print(queue.metrics())              # {'pending': 0, ..., 'done': 1, ...}
```

What you get:

- **Delay & priority** — `enqueue(..., delay=60, priority=10)`;
  higher priority first, then earliest due time.
- **Retries** — exponential backoff with jitter
  (`backoff_base`/`backoff_max` on the queue), then the job lands in
  the **dead-letter** state: inspect with `queue.dead_letters()`,
  fix the bug, `queue.requeue_dead(job_id)`.
- **Idempotency keys** — re-enqueueing a key returns the existing
  job id, so a retried request handler cannot double-enqueue.
- **Multi-worker safe** on one host/filesystem: claims run under
  `BEGIN IMMEDIATE`, so threads/processes never claim the same row.
  Run `await worker.run_forever()` in a second process, or as an ECS
  sidecar container sharing a volume with the web task; for small
  apps, `asyncio.create_task(worker.run_forever())` beside the app
  is fine. `await worker.stop()` drains in-flight jobs gracefully.
- **Housekeeping** — `queue.purge()` deletes old done/dead rows
  (bounding table and idempotency-key growth); schedule it daily.
  `queue.metrics()` gives counts by status + oldest pending age.

!!! warning "At-least-once, not exactly-once"
    A worker can die after doing the work but before marking it
    done; the job then runs again. Make handlers idempotent (or
    dedupe on a business key). Payloads are JSON, capped at 256 KiB —
    store blobs in `darter.storage` and enqueue the key.

**Scaling past one host:** SQLite over NFS is not safe. The store
interface is a documented protocol (`darter.jobs.JobStore`); a
Postgres implementation keeps every method and changes only the
claim to `... FOR UPDATE SKIP LOCKED`. Worker, retries, DLQ and
metrics above the store do not change.

## 3. Webhooks out

A webhook receiver needs to know a delivery really came from you and
is not a replay of last week's capture. Every delivery is signed:

```text
X-Darter-Event: order.paid
X-Darter-Delivery: <unique id>
X-Darter-Signature: t=<unix>,v1=<hmac-sha256 of "<t>.<body>">
```

```python
import asyncio

from darter.webhooks import WebhookDispatcher, verify

async def fake_receiver(url, headers, body):
    # In production the default sender POSTs with urllib; a sender is
    # injectable exactly so tests (and this example) stay offline.
    ok = verify("endpoint-secret", body,
                headers["x-darter-signature"])
    print("receiver verified signature:", ok)   # True
    return 200

hooks = WebhookDispatcher(fake_receiver)
delivery = asyncio.run(hooks.deliver(
    "https://example.com/hooks", event="order.paid",
    payload={"order_id": 42}, secret="endpoint-secret"))
print(delivery.status, delivery.attempts)       # delivered 1
print(hooks.metrics)
```

Behaviour:

- Retries on network errors, `408`, `429`, `5xx` with a bounded
  schedule (default delays 5s, 30s, 2m, 10m, 30m between attempts);
  other `4xx` are permanent and stop immediately. Redirects are not
  followed — a 3xx is a failure, not a success.
- Exhausted/permanent failures land in `hooks.dead_letters`
  (bounded); every delivery is in `hooks.log` (bounded);
  `hooks.metrics` counts attempted/delivered/dead/retried.
- `deliver()` retries inline. To avoid blocking the caller, use
  `hooks.enqueue(...)` + `await hooks.process_due()` from a
  scheduled task, or `await hooks.run_forever(stop=event)`.
- The dispatcher is in-process. For deliveries that must survive a
  restart, enqueue a durable job whose handler calls `deliver()` —
  the queue gives persistence, this module gives signing/retries.
- **Receivers** verify the raw body bytes (not re-serialised JSON);
  timestamps outside a 5-minute window (past or future) are rejected.
  Dedupe on `X-Darter-Delivery`:

```python
from darter.webhooks import verify   # submodule-only, not top-level

@app.post("/hooks/incoming")
async def incoming(request):
    ok = verify(SECRET, request.body,
                request.header("x-darter-signature", ""))
    if not ok:
        return 401, {"error": "bad signature"}
    delivery_id = request.header("x-darter-delivery")  # dedupe on this
    return {"ok": True}
```

  Note: a space after the comma in the signature header fails
  verification, and there is no multi-secret rotation — try each
  secret yourself during rotation. Never deliver to user-supplied
  URLs unchecked (no SSRF guard); only 2xx counts as delivered.

## 4. Storage: local disk ⇄ S3

One async API; swap the constructor to move from dev to prod. Keys
are `/`-separated relative paths — absolute paths, `..`, backslashes
and empty segments are rejected, and local paths are re-checked
after symlink resolution, so a key can never escape the root.

```python
import asyncio
import tempfile

from darter.storage import LocalStorage

async def main():
    store = LocalStorage(tempfile.mkdtemp(),
                         secret="change-me-at-least-16-chars",
                         max_size=10 * 1024 * 1024,
                         allowed_content_types=["image/png", "text/plain"])
    info = await store.put("avatars/u1.txt", b"hello",
                           content_type="text/plain")
    print(info.key, info.size, info.etag[:8])
    print(await store.get("avatars/u1.txt"))    # b'hello'
    print([o.key for o in await store.list("avatars/")])
    url = store.presign_get("avatars/u1.txt", expires_in=600)
    print(url.split("?")[0])                    # /files/avatars/u1.txt

asyncio.run(main())
```

`put` accepts bytes, a sync iterable, or an async iterable of chunks
(not `str`); local writes stream to a temp file and rename atomically,
enforcing `max_size` as they go. Reading back in chunks is
`async for chunk in await store.stream(key)` — note the `await`.
`get`/`info`/`exists`/`delete`/`list(prefix, limit=...)` behave the
same on both backends, and both keep simple `store.metrics` counters.

S3 needs no boto3: requests and presigned URLs are SigV4-signed with
the stdlib and sent via urllib in a thread.

```python
from darter.storage import S3Storage

store = S3Storage(
    "my-bucket", region="eu-west-1",
    access_key="AKIA...", secret_key="...",   # from env/config!
)
# Same API as LocalStorage:
#   await store.put("avatars/u1.png", data, content_type="image/png")
#   await store.get("avatars/u1.png")
print(store.presign_put("avatars/u1.png", expires_in=900,
                        content_type="image/png").split("?")[0])
# https://my-bucket.s3.eu-west-1.amazonaws.com/avatars/u1.png
```

Presigned URLs are bearer tokens until they expire (max 7 days, the
SigV4 limit) — keep `expires_in` short. For local storage, serve the
signed URL from your own route: parse `method`/`expires`/`signature`
from the query, check `store.verify_signed(key, ...)`, then stream
the object. S3-compatible stores (MinIO etc.) work via
`endpoint="https://..."` (path-style URLs).

Honest limits: S3 `put` buffers the object in memory (single-part
PUT, bounded by `max_size`) and S3 `stream` yields chunks of the
fetched body — multi-GB multipart upload is out of scope. Local
`put`/`stream` are truly streaming.

## Common mistakes

- **Paging by a non-unique column** — ties make cursors ambiguous;
  end the ordering with `id` (list paging raises on duplicate keys).
- **Treating jobs/webhooks as exactly-once** — both are
  at-least-once; dedupe on idempotency/delivery keys.
- **Verifying a webhook against re-serialised JSON** — verify the
  raw body bytes you received.
- **Long-lived presigned URLs** — anyone with the link has the
  object until expiry; minutes, not days, for private files.
- **SQLite jobs on NFS / across hosts** — one host/filesystem, or
  move the store to Postgres (`JobStore` protocol).
