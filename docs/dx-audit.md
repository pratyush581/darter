# DX parity audit vs Litestar (Phase 3)

Side-by-side for common tasks. "Lines" = user code for the task,
excluding imports/app creation shared by both.

| Task | Litestar | Darter | Verdict |
|---|---|---|---|
| Hello JSON | `@get("/")` handler + `Litestar([hello])` registration list | `@app.get("/")`, no registration list | Darter fewer lines |
| Path/query params | typed, `{id:int}` converter in path | typed, `{id}` + annotation conversion | Parity (converter syntax differs) |
| Body validation | dataclass/pydantic/msgspec param, 400 on error | dataclass/TypedDict/pydantic/msgspec param, 422 with readable message | Parity (Phase 3) |
| DI | `Provide` + `dependencies={}` per handler/app, sync/async, teardown | type-hint provider or `Depends(factory)`, scopes, overrides; no teardown/nested deps | Litestar ahead on teardown/nesting |
| Middleware | ASGI middleware classes, CORS built-in | function middleware `(request, next)`; no built-in CORS | Litestar ahead (CORS) |
| Errors | exception handlers, problem details | `@app.error(Type)`, JSON `{"error": ...}` | Parity-ish; no problem-details format |
| File upload | `UploadFile`, multipart parsing | declarative `max_size`/`types` on route + `request.parts()`/`multipart()` | Darter fewer lines for limits |
| Websockets | handler + channels | pause/unpause, rooms, resume pattern | Darter ahead |
| SSE | first-class | first-class (retry/keepalive/Last-Event-ID) | Parity |
| Config | DIY (env/dataclass) | YAML/TOML/JSON + env overrides + typed validation built in | Darter ahead |
| Testing | TestClient (sync, httpx-based) | `darter.testing.TestClient` sync, stdlib only, real sockets | Parity (Phase 3); no WS test helper yet |
| OpenAPI | generated + Swagger/ReDoc/Scalar, DTOs | generated 3.1 + Swagger/ReDoc at `/docs`, on by default | Parity-ish; no DTO layer, no Scalar |
| Background jobs | DIY / plugins | `app.spawn`, `@app.schedule` built in | Darter ahead |
| Response helpers | Response/Redirect/File etc. | Response.json/text/html/redirect/stream, send_file+Range | Parity-ish |

Remaining gaps, honestly: DI teardown + nested dependencies, built-in
CORS, problem-details errors, DTO layer, websocket test client,
header/cookie parameter injection, OpenAPI security schemes. None are
claimed shipped; see `docs/status.md`.
