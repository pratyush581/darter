# Testing

`darter.testing.TestClient` drives your app over **real sockets** on an
ephemeral port, synchronously — no async test boilerplate, no mocking
the framework. It runs the pure-Python engine (the reference
implementation) in a background thread; requests go through
`http.client`.

!!! tip "What this means"
    Tests exercise the same dispatch, DI, middleware and error mapping
    as production. What they do *not* exercise is the Rust engine's
    wire behaviour — that is covered by the framework's own parity
    tests; your handler logic is engine-independent.

## How do I test…? (the short answers)

| Question | Answer |
|---|---|
| A normal endpoint? | `with TestClient(app) as client: client.get(...)` / `client.post(..., json=...)` |
| With a fake database / service? | `app.override(Database, lambda: FakeDatabase())`, reset in `finally` |
| An error response? | Assert on `resp.status_code` and the problem-details body (`resp.json()["status"]`) |
| An upload? | `client.post("/upload", body=multipart_bytes, headers={"content-type": "multipart/form-data; boundary=B"})` |
| A download / Range request? | `client.get("/files/x", headers={"range": "bytes=5-9"})`, assert `206` + body |
| An SSE stream? | `client.get("/events")` and assert on `resp.text` — works for streams that *end*; a never-ending live tail will block, so test the replay/finite form |
| Logs? | `App(log_sink=records.append)`, assert on record dicts |
| A websocket? | No sync-client helper yet: serve with `await app.serve("127.0.0.1", 0)` in an async test and drive it with a websocket client. (Honest gap — see [Status](../status.md).) |
| Background work (`app.spawn`)? | Assert on its *effect* (a list the task appends to, a fake it calls) after a short wait; don't assert on timing |

## Basic example

```python
import darter
from darter.testing import TestClient

app = darter.App()

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}

def test_get_user():
    with TestClient(app) as client:
        resp = client.get("/users/42", params={"limit": 5})
        assert resp.status_code == 200
        assert resp.json() == {"user_id": 42, "limit": 5}
```

`TestClient` is a context manager: entering starts the server, exiting
shuts it down (connections closed, scheduler stopped). Using it without
`with` raises `RuntimeError` — by design, so ports and threads never
leak between tests.

## Requests

```python
with TestClient(app) as client:
    client.get("/items", params={"q": "hi"}, headers={"x-token": "t"})
    client.post("/items", json={"name": "x", "price": 2})
    client.put("/items/1", json={"name": "y"})
    client.patch("/items/1", json={"price": 3})
    client.delete("/items/1")
    client.head("/items")
    client.request("PURGE", "/cache")          # any method
    client.post("/raw", body=b"...", headers={"content-type": "text/plain"})
```

| Argument | Meaning |
|---|---|
| `params={...}` | Query string (URL-encoded for you) |
| `json=...` | JSON body + `content-type: application/json` |
| `body=bytes\|str` | Raw body (str is UTF-8 encoded) |
| `headers={...}` | Request headers |
| `timeout=10.0` | Per-request timeout in seconds |

## Responses

```python
resp = client.get("/users/42")
resp.status_code   # 200 (resp.status is an alias)
resp.json()        # parsed JSON body
resp.text          # body decoded as UTF-8 (property, not a method)
resp.content       # raw bytes (resp.body is an alias)
resp.headers       # dict with lower-cased keys
```

## Overriding dependencies

The DI override seam exists for tests: swap the real database for a fake
without touching handler code, then reset.

```python
class Database:
    name = "real"

app = darter.App()
app.provide(Database, Database, scope="app")

@app.get("/db")
async def db_info(db: Database = darter.DI(Database)):
    return {"name": db.name}

def test_db_override():
    with TestClient(app) as client:
        assert client.get("/db").json() == {"name": "real"}
        app.override(Database, lambda: type("Fake", (), {"name": "fake"})())
        assert client.get("/db").json() == {"name": "fake"}
        app.providers.reset_overrides()
```

Overrides inherit the registered provider's scope unless you pass
`scope=`; resetting evicts cached app-scoped instances so the next
request rebuilds the real thing. See
[Dependency injection](dependency-injection.md).

## Testing the battle-ready surface

The same client covers the production behaviours — assert on status,
headers and problem-details bodies:

```python
def test_problem_details():
    with TestClient(app) as client:
        resp = client.get("/nope")
        assert resp.status_code == 404
        assert resp.headers["content-type"].startswith(
            "application/problem+json")
        assert resp.json()["status"] == 404
```

CORS preflights, readiness (`/readyz` → 503 when a check fails), prefix
mounting and body limits are all plain HTTP — test them the same way.
See [Battle-ready](battle-ready.md).

## Capturing logs

Pass a `log_sink` and assert on records instead of scraping stdout:

```python
records = []
app = darter.App(log_sink=records.append)
# ... drive requests ...
assert any(r["event"] == "charged" for r in records)
```

See [Logging](logging.md).

## pytest notes

- Plain `def test_...` functions work — no `pytest-asyncio` needed for
  `TestClient` tests. (The framework's own suite uses async tests
  against `app.serve()` for engine-level behaviour; your app tests
  don't need to.)
- Build a fresh `App` per test module (or per test) rather than sharing
  one: providers, overrides, sessions and scheduler state are per-app,
  and a fresh app is cheaper than resetting all of it.
- `App(docs=False)` in tests skips generating the OpenAPI routes when
  you don't need them; keep docs on in at least one test if you assert
  on `/openapi.json`.

## Common mistakes

- **`resp.text()` with parentheses.** On `TestResponse`, `text` is a
  property; `json()` is the method. (The framework's internal test
  client differs — don't copy its idioms.)
- **Forgetting the `with`.** No context manager, no server.
- **Asserting on Rust-only behaviour.** `TestClient` is the Python
  engine; static routes still answer correctly, they just don't prove
  the zero-Python-crossing path.
- **Leaking overrides between tests.** `reset_overrides()` in a fixture
  teardown, or a fresh app per test.
