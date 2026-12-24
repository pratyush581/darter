# Static fast-path routes

Some responses never change: a health check, a version string, a fixed payload.
Static routes pre-build those responses once, so serving them costs almost nothing.

!!! tip "What this means"
    No handler runs, no middleware runs, no dependency is resolved — the pre-built bytes go straight out. On the Rust engine the response is served without crossing into Python at all. This is the cheapest route Darter has; use it for anything constant.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Add a health check for my load balancer/container? | `app.health_route()` → `GET /healthz` `{"status": "ok"}` |
| Serve a fixed version/config payload cheaply? | `@app.static("/version")` or `app.static_route("/version", {...})` |
| Serve files from a directory? | Not this — a normal route + `await darter.send_file(...)` ([uploads & downloads](uploads-downloads.md)) |
| Protect a static route with auth? | You can't: middleware/DI don't run. If it needs auth, it's a normal handler |

## Basic example

```python
import darter

app = darter.App()

app.health_route()                                   # GET /healthz
app.static_route("/plain", "hello", headers={"x-test": "1"})

@app.static("/version")
def version():
    return {"version": "1.2.3"}
```

`app.health_route()` answers `GET /healthz` with `{"status": "ok"}` — the path is the only thing you can configure (`app.health_route("/health")`). Point your load balancer or container health check at it; it stays fast even when the rest of the app is busy.

## The three forms

| Form | Use when |
|---|---|
| `app.health_route(path="/healthz")` | You just need a health check |
| `app.static_route(path, value, ...)` | You have the value and want headers/status control |
| `@app.static(path)` | Computing the value takes a line or two of code |

The value is coerced once, at registration, with the usual rules: `dict`/`list` → JSON, `str` → text, `bytes` → octet-stream. Streaming values are rejected with `ValueError`.

| `static_route` option | Default | Meaning |
|---|---|---|
| `method` | `"GET"` | HTTP method to answer |
| `status` | `200` | Response status |
| `headers` | `None` | Extra response headers as a dict |
| `content_type` | Inferred from the value | Override the `Content-Type` |

`@app.static(path, method="GET", status=200)` runs your function **once, at registration**, and freezes the result. It must be a plain sync function — an `async def` raises `TypeError` — and it has no `headers`/`content_type` options; use `static_route` for those. The decorator returns your function unchanged.

## What static routes skip

Because the response is pre-built, none of the usual machinery runs for these routes:

- No handler invocation (there is no per-request code at all)
- No middleware
- No dependency injection
- No access-log line

That is the point — but it also means no auth check, no per-request header, no counting. If a response depends on the request in any way, it is not a static route; write a normal handler.

Paths may contain `{param}` segments; they match as usual but the captured values are ignored, since nothing runs to receive them. `HEAD` on a static `GET` route works, with the body suppressed.

## Static route or normal handler?

| Question | If yes |
|---|---|
| Is the response identical for every caller, forever (until redeploy)? | Static route |
| Does it depend on headers, auth, query, or the clock? | Normal handler |
| Is it a file on disk that may change or be range-requested? | Handler + `send_file` |
| Must middleware (auth, logging, CORS) apply to it? | Normal handler |

A version endpoint is the borderline case: the version is fixed per deploy, so `@app.static("/version")` is right — it updates when you redeploy, which is exactly when the version changes.

## Advanced / internals

- Registration coerces and freezes the response bytes immediately, so mutating the dict you passed in afterwards has no effect on what is served.
- On the Python engine the pre-built response is returned directly from dispatch; on the Rust engine it never enters Python. Either way the semantics are identical — only the cost differs.
- Static routes are for constant **responses**, not for serving a directory of files. For files on disk, use a normal route with `await darter.send_file(...)` (see Uploads and downloads).

## Common mistakes

- **Expecting `@app.static` to re-run per request.** It runs once at startup; a timestamp or counter frozen at boot is the tell-tale sign.
- **Making the static function `async`.** It must be sync, and Darter raises `TypeError` if it is not.
- **Putting anything request-dependent behind a static route** — auth, tenancy, feature flags. Middleware and handlers do not run, so none of it applies.
- **Using static routes as a file server.** They hold one frozen value each; files belong in `send_file`.
