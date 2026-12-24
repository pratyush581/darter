# Middleware, errors, and logging

Middleware wraps every request: code that runs before and after your handler, for cross-cutting concerns like auth checks and response headers.
Error handlers turn exceptions into responses, so handlers can `raise` instead of building error replies.

!!! tip "What this means"
    Write the check once in middleware instead of in every handler, and `raise darter.NotFound("no such user")` instead of returning error dicts by hand. Darter maps the exception to the right status and JSON body.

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

A middleware receives `(request, next_call)`. `await next_call()` runs the rest of the chain and the handler; whatever you return is coerced to a response the same way handler returns are. Not calling `next_call()` short-circuits the request — that is how an auth middleware rejects early. Sync middleware is allowed too. The first middleware registered is the outermost. Use `request.state` (a plain dict) to pass data from middleware to handler.

!!! tip "What this means"
    Think of middleware as layers of an onion around your handler: first registered, first to see the request, last to see the response.

There is **no built-in middleware** — no CORS, auth, or gzip ships with Darter. A CORS middleware, for example, is yours to write (set `access-control-allow-origin` on the response, and handle preflight with an explicit `@app.options` route if needed).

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
| `ServiceUnavailable` | 503 |
| `HTTPError(message, status=..., headers=...)` | Any status you pass |

The default body is `{"error": message}` JSON with the exception's status and headers. An unhandled non-HTTP exception becomes `500 {"error": "Internal Server Error"}` and is logged — or re-raised when the app runs with `debug=True`, which is what you want in development. A custom handler that itself raises also degrades to a logged `500`. Custom handlers for `NotFound`/`MethodNotAllowed` do apply to the automatic 404/405 responses, even though middleware does not run for them.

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

`app.logger` also offers `.debug/.warning/.error(event, **fields)` and `.bind(**fields)` for a child logger with fields attached to every record.

## Common mistakes

- **Expecting middleware on websockets or static routes.** It does not run there; put websocket auth checks inside the websocket handler.
- **Writing an error handler that takes `request`.** It receives only the exception.
- **Returning an error dict with a `200`.** `raise` the matching exception, or return a `(status, payload)` tuple.
- **Assuming request logging is on.** It is opt-in; see the warning above.
- **Shipping `debug=True`.** Unhandled exceptions re-raise instead of becoming a clean `500`.
