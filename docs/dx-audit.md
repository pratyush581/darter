# DX parity audit vs Litestar (Phase 4)

Side-by-side for common tasks. "Lines" = user code for the task,
excluding imports/app creation shared by both.

| Task | Litestar | Darter | Verdict |
|---|---|---|---|
| Hello JSON | `@get("/")` handler + `Litestar([hello])` registration list | `@app.get("/")`, no registration list | Darter fewer lines |
| Path/query params | typed, `{id:int}` converter in path | typed, `{id}` + annotation conversion | Parity (converter syntax differs) |
| Body validation | dataclass/pydantic/msgspec param, 400 on error | dataclass/TypedDict/pydantic/msgspec param, 422 with readable message | Parity (Phase 3) |
| DI | `Provide` + `dependencies={}` per handler/app, sync/async, teardown | type-hint provider (scopes, overrides) or `Depends(factory)` with nesting + generator teardown | Parity (Phase 4) |
| Middleware | ASGI middleware classes, CORS built-in | function middleware `(request, next)`; `app.add_cors(...)` built in | Parity-ish; no ASGI ecosystem |
| Errors | exception handlers, problem details | `@app.error(Type)`, RFC 7807 problem details by default | Parity (Phase 4) |
| File upload | `UploadFile`, multipart parsing | declarative `max_size`/`types` on route + `request.parts()`/`multipart()` | Darter fewer lines for limits |
| Websockets | handler + channels | pause/unpause flow control, `ws.gate()` approval pause, rooms, resume pattern | Darter ahead |
| SSE | first-class | first-class (retry/keepalive/Last-Event-ID) | Parity |
| Config | DIY (env/dataclass) | YAML/TOML/JSON + env-wise files (`{env}`/`DARTER_ENV`) + deep-merge env overrides + typed validation built in | Darter ahead |
| Testing | TestClient (sync, httpx-based) | `darter.testing.TestClient` sync, stdlib only, real sockets | Parity (Phase 3); no WS test helper yet |
| OpenAPI | generated + Swagger/ReDoc/Scalar, DTOs | generated 3.1 + Swagger/ReDoc at `/docs`, security schemes, on by default | Parity-ish; no DTO layer, no Scalar |
| Header/cookie params | typed injection | `darter.Header()` / `darter.Cookie()` injection | Parity (Phase 4) |
| Health/readiness, timeouts, prefix | DIY / plugins | `/healthz` vs `/readyz` + checks, request timeouts, `App(prefix=...)`, graceful drain | Darter ahead (Phase 4) |
| Background jobs | DIY / plugins | `app.spawn`, `@app.schedule` built in | Darter ahead |
| Response helpers | Response/Redirect/File etc. | Response.json/text/html/redirect/stream, send_file+Range | Parity-ish |

Phase 4 closed: DI teardown + nested dependencies, built-in CORS,
problem-details errors, header/cookie parameter injection, OpenAPI
security schemes, readiness/timeouts/prefix/drain, env-wise config,
websocket gate approval pauses. Remaining gaps,
honestly: DTO layer, websocket test client, Scalar UI, ASGI ecosystem,
TLS/HTTP2, maturity. See `docs/status.md`.
