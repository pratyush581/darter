# Middleware & errors

Middleware wraps every request: code that runs before and after your handler, for cross-cutting concerns like auth checks and response headers.
Error handlers turn exceptions into responses, so handlers can `raise` instead of building error replies.

!!! tip "What this means"
    Write the check once in middleware instead of in every handler, and `raise darter.NotFound("no such user")` instead of returning error dicts by hand. Darter maps the exception to the right status and JSON body.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Run code before/after every HTTP handler? | `@app.middleware` (inner: wraps handler only) or `app.add_middleware(mw)` (outer: wraps dispatch incl. error mapping) |
| Reject a request early (auth, rate limit)? | Return/raise *without* calling `next_call()` (short-circuit), or protect per-route with `Depends` — see [protecting a route](battle-ready.md#protecting-a-route-end-to-end) |
| Add a header to every response, errors included? | **Outer** middleware via `app.add_middleware(...)` — inner middleware never sees error responses |
| Pass data from middleware to the handler? | `request.state["user"] = ...` (a plain dict) |
| Return a 404/401/403 with a message? | `raise darter.NotFound("...")` / `Unauthorized` / `Forbidden` |
| Map my own exception type to a response? | `@app.error(MyError)` handler returning `(status, payload)` |
| What does the client receive on error? | RFC 7807 problem details JSON (`type`/`title`/`status`/`detail`/`instance`) by default |

```mermaid
flowchart LR
    C[Client] --> M1[Middleware 1<br/>first registered = outermost]
    M1 --> M2[Middleware 2]
    M2 --> H[Handler]
    H --> M2
    M2 --> M1
    M1 --> C
```

The onion rule: first registered sees the request first and the response
last. Middleware runs for dispatched HTTP routes only — **not** websockets,
static routes, or automatic 404/405s — so websocket auth checks belong
inside the websocket handler.

## Middleware: basic example

```python
import darter

app = darter.App()

@app.middleware
async def add_header(request, next_call):
    response = await next_call()
    if not isinstance(response, darter.Response):
        response = darter.Response.json(response)
    response.headers.append(("x-frame-options", "DENY"))
    return response
```

A middleware receives `(request, next_call)`. `await next_call()` runs
the rest of the chain and the handler. Not calling `next_call()`
short-circuits the request. Use `request.state` (a plain dict) to pass
data from middleware to handler.

**Inner vs outer — pick deliberately:**

- `@app.middleware` is **inner**: it wraps the handler only, after
  body-limit/security/validation checks. It does not run for
  validation errors, and if the handler raises, code after
  `await next_call()` does not run — so the header example above does
  **not** add the header to error responses. Return values are coerced
  like handler returns; sync middleware is allowed; raising
  `darter.Forbidden` maps to 403.
- `app.add_middleware(mw)` is **outer**: it wraps the whole dispatch
  including error mapping, so `await next_call()` returns a `Response`
  even for mapped errors — use it for headers-on-everything, logging,
  auth that must see failures. Outer middleware must return a
  `Response` (no coercion) and should return an error `Response`
  itself rather than raising `HTTPError` (that becomes a generic 500).
- All outer middleware wraps all inner middleware regardless of
  registration order; within each chain, first registered is outermost.
  Neither runs for websockets, static fast-path routes, or router
  404/405s.

!!! tip "What this means"
    Think of middleware as layers of an onion around your handler: first registered, first to see the request, last to see the response.

CORS is built in — `app.add_cors(origins=[...])`, preflight included (see [Battle-ready](battle-ready.md#cors)). So are request-id, gzip and rate-limit middleware (`app.add_request_id()`, `app.add_gzip()`, `app.add_rate_limit(...)`) and auth enforcement helpers (`darter.api_key_dependency` / `bearer_dependency` as `Depends` factories; security *schemes* document auth in OpenAPI — see [Battle-ready](battle-ready.md#security-schemes)). All of it is in [CLI, lifespan & modern apps](modern-apps.md).

Middleware runs only for dispatched HTTP routes: **not** for websockets, static routes, or the automatic `404`/`405`/`OPTIONS` responses.

## Errors: raise, don't return

```python
class DomainError(Exception): ...

@app.error(DomainError)
async def handle_domain(exc: DomainError):     # sync def also OK
    return 418, {"domain": str(exc)}

@app.get("/gone")
async def gone():
    raise darter.HTTPError("gone", status=410)
```

`@app.error(ExceptionType)` registers a handler that receives just the exception — no `request` argument. The most specific class in the exception's hierarchy wins, so a handler for a subclass beats one for its parent. Return values are coerced like handler returns, including `(status, payload)` tuples. Returning `None` falls through to the default mapping.

Built-in HTTP exceptions, all importable from `darter`:

| Exception | Status |
|---|---|
| `BadRequest` | 400 |
| `Unauthorized` | 401 |
| `Forbidden` | 403 |
| `NotFound` | 404 |
| `MethodNotAllowed` | 405 |
| `PayloadTooLarge` | 413 |
| `UnsupportedMediaType` | 415 |
| `Conflict` | 409 |
| `ValidationError` | 422 |
| `TooManyRequests` | 429 |
| `ServiceUnavailable` | 503 |
| `GatewayTimeout` | 504 |
| `HTTPError(message, status=..., headers=...)` | Any status you pass |

The default body is an [RFC 7807 problem-details](battle-ready.md#problem-details-rfc-7807) document (`application/problem+json`: `type`/`title`/`status`/`detail`/`instance`) with the exception's status and headers; `App(problem_details=False)` restores the legacy `{"error": message}` shape. An unhandled non-HTTP exception becomes a generic `500` problem (internals logged, never leaked) — or re-raised when the app runs with `debug=True`, which is what you want in development. A custom handler that itself raises also degrades to a logged `500`. Custom handlers for `NotFound`/`MethodNotAllowed` do apply to the automatic 404/405 responses, even though middleware does not run for them.

## Logging

Logs are structured JSON lines on stdout. Log from anywhere:

```python
records: list[dict] = []
app = darter.App(access_log=0.1, log_sink=records.append, log_level="debug")
app.logger.info("example_ready", hint="try /ws/demo")
```

| Option | Meaning |
|---|---|
| `log_level="debug"` | `"debug"`, `"info"`, `"warning"`, or `"error"` |
| `log_sink=callable` | Replace stdout; receives each record as a `dict` |
| `access_log=True` | One `request` record per request (method, path, status, duration) |
| `access_log=0.1` | Deterministic 1-in-10 sampling of access records |

!!! warning "The access log is off by default"
    Per-request log lines only appear if you opt in with `access_log=...`, the `access_log` config key, or the `DARTER_ACCESS_LOG` environment variable (precedence: argument > env > config > off). Static routes, 404/405s, and websocket connections never produce an access line.

`app.logger` also offers `.debug/.warning/.error(event, **fields)`, `.bind(**fields)` child loggers, and request-context binding (`bind_context` / `logger.context(...)`) that follows handlers, DI and `app.spawn` background tasks. Full guide: [Logging](logging.md).

## Common mistakes

- **Expecting middleware on websockets or static routes.** It does not run there; put websocket auth checks inside the websocket handler.
- **Writing an error handler that takes `request`.** It receives only the exception.
- **Returning an error dict with a `200`.** `raise` the matching exception, or return a `(status, payload)` tuple.
- **Assuming request logging is on.** It is opt-in; see the warning above.
- **Shipping `debug=True`.** Unhandled exceptions re-raise instead of becoming a clean `500`.
