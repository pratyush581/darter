# HTTP core

```python
import darter

app = darter.App(log_level="info")
```

## Routes and methods

Darter has helpers for the common methods and `app.route()` for anything else,
including custom HTTP methods:

```python
@app.get("/users/{user_id}")
async def get_user(user_id: int):
    return {"user_id": user_id}

@app.post("/users")
async def create_user(request):
    return {"created": await request.json()}

@app.route("/cache", methods=("PURGE",))
async def purge(request):
    return {"purged": True}
```

Path parameters are declared with `{name}` and converted using the handler's
type hint (`int`, `float`, `bool`, or `str`). A bad conversion becomes a
`400 Bad Request`:

```python
@app.get("/users/{user_id}/items/{item_id}")
async def item(user_id: int, item_id: int, limit: int = 10, q: str = ""):
    return {"user_id": user_id, "item_id": item_id, "limit": limit, "q": q}
```

Query parameters come from the handler signature: a parameter with a default is
optional, a required parameter without a default raises `400` when missing.
Body, header and cookie access live on `request`:

```python
@app.post("/echo")
async def echo(request):
    return {
        "body": request.body,               # bytes (buffered requests)
        "json": await request.json(),       # parsed JSON body
        "token": request.headers.get("authorization"),
        "session": request.cookies.get("session"),
        "last_event_id": request.last_event_id(),
    }
```

`request.body_stream()` yields the body as chunks for streaming routes
(`stream_body=True`) and for buffered requests; `request.text()` and
`request.form()` are also available.

## Responses

A handler can return:

- a `darter.Response` (see the helpers below),
- a `dict` or `list` → JSON response,
- a `str` → `text/plain`,
- `bytes` → `application/octet-stream`,
- `None` → `204 No Content`,
- `(status, value)` → the value converted as above with that status,
- an async iterator → a `text/event-stream` streaming response.

```python
from darter import Response

@app.get("/health")
async def health():
    return Response.json({"ok": True})

@app.get("/old")
async def old():
    return Response.redirect("/new", status=302)

@app.get("/stream")
async def stream():
    async def source():
        yield b"hello "
        yield b"streamed"
    return Response.stream(source, content_type="text/plain")
```

`Response.empty(204)` sends no body. `HEAD` requests fall back to the `GET`
route and suppress the body; `204` and `304` responses suppress the body too.
`OPTIONS` on a known path returns the `Allow` header with the route's methods.

## Editable routes and middleware

Route options are passed on the decorator:

```python
@app.post("/upload", stream_body=True, max_size="10MB",
          types=["image/*", ".pdf"])
async def upload(request):
    ...
```

Middleware receives `(request, call_next)`; `await call_next()` runs the rest
of the chain and returns the response:

```python
@app.middleware
async def add_request_id(request, call_next):
    response = await call_next()
    response.headers.append(("x-request-id", "abc123"))
    return response
```

## Errors

`darter` ships `HTTPError` and subclasses (`BadRequest`, `Unauthorized`,
`Forbidden`, `NotFound`, `MethodNotAllowed`, `RequestTimeout`,
`PayloadTooLarge`, `UnsupportedMediaType`, `ServiceUnavailable`). Each carries
a status code; the default handler returns `{"error": message}`.

Map your own exceptions to responses with `@app.error`:

```python
class DomainError(Exception):
    pass

@app.error(DomainError)
def domain_error(exc: DomainError):
    return darter.Response.json({"domain": str(exc)}, status=418)
```

Unhandled exceptions become `500 Internal Server Error`. With `debug=True`, the
exception is re-raised instead (useful in tests and local development).

## Logging

`App(log_level=...)` or `DARTER_LOG_LEVEL` controls the JSON-lines logger
(`debug`, `info`, `warning`, `error`). Each request emits one structured line
with `request_id`, `method`, `path`, `status` and `duration_ms`; background
task and scheduled-job failures are logged with the error type and message.
Pass `log_level="warning"` in benchmarks or quiet production services.

```json
{"ts":"2026-12-22T12:00:00.000Z","level":"info","logger":"darter","event":"request","request_id":"9f2a1c3d4e5f","method":"GET","path":"/users/42","status":200,"duration_ms":0.42}
```

## Engines

`app.run(host, port)` uses the Rust core when `darter._core` is installed and
the pure-Python asyncio engine otherwise. `await app.serve(host, port)` always
uses the Python engine and is what the test harness uses for real sockets.
Both engines share the same app, routing, dependency injection and handler API.
