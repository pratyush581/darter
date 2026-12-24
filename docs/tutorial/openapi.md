# OpenAPI & docs UI

Darter generates an **OpenAPI 3.1** document from your route table and
serves interactive docs next to it — on by default, zero annotations
required beyond the type hints you already write.

| URL | What |
|---|---|
| `/openapi.json` | The generated OpenAPI 3.1 schema |
| `/docs` | Swagger UI |
| `/redoc` | ReDoc |

!!! tip "What this means"
    Write handlers with type hints and you get browsable, try-it-out API
    docs for free. The schema is generated from the final route table at
    serve time, so it cannot drift from the routes you registered.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| See my API docs? | Run the app, open `/docs` (Swagger UI) or `/redoc`. On by default |
| Get the machine-readable schema (codegen, contract tests)? | `GET /openapi.json`, or `app.openapi_schema()` in Python |
| Make an endpoint's docs richer? | Type hints + docstring, plus `tags=[...]`, `summary="..."`, `status_code=201` on the route |
| Document a request body? | Take a model parameter (dataclass/TypedDict/pydantic/msgspec) — it becomes the `requestBody` schema *and* is validated (422) |
| Show an Authorize button / document auth? | Register a security scheme and tag routes with `security=` — [Battle-ready](battle-ready.md#security-schemes). Enforcement is still your `Depends`/middleware code |
| Turn docs off / move them in production? | `App(docs=False)`, or `docs_path=`/`openapi_path=`/`redoc_path=None` |
| Serve docs under my `/api` prefix? | `App(prefix="/api")` moves docs + schema with the routes — [prefix mounting](battle-ready.md#prefix-mounting-behind-a-proxy-root_path) |

Jargon, once: *OpenAPI* is the standard JSON description of an HTTP API
(paths, parameters, bodies, responses). *Swagger UI* and *ReDoc* are two
browsers for that description — same schema, different presentation.
Generating clients or docs from `/openapi.json` is what the schema is for.

## Basic example

```python
import darter

app = darter.App(title="Billing API", version="1.2.0",
                 description="Charges, refunds, receipts.")
app.health_route()

@app.get("/users/{user_id}", tags=["users"], summary="Fetch one user")
async def get_user(user_id: int, limit: int = 10) -> dict:
    """Fetch a user by id.

    Longer description text becomes the operation description.
    """
    return {"user_id": user_id, "limit": limit}

app.run("127.0.0.1", 8000)
# → http://127.0.0.1:8000/docs
```

What gets inferred:

- **Paths & methods** from the route table. Websocket routes are
  excluded (OpenAPI has no websocket operations); static/health routes
  are included.
- **Path parameters** from `{name}` segments, typed by the handler
  annotation (`int` → `{"type": "integer"}`), always `required`.
- **Query parameters** from the remaining scalar parameters; required
  when there is no default, and scalar defaults are emitted as schema
  `default`s.
- **Request body** from a model parameter (dataclass / TypedDict /
  pydantic / msgspec Struct — see
  [Depends & validation](depends-validation.md)), a parameter named
  `body`/`payload`/`data`/`input`/`request_body`, or as
  `multipart/form-data` for upload routes (`max_size`/`types`).
- **Response schema** from the return annotation; documented status
  from `status_code=` (default 200 — metadata only; the wire status
  comes from your return value, e.g. `return 201, {...}`). SSE routes
  document
  `text/event-stream`.
- **Tags** from `tags=[...]`, else the first path segment; **summary**
  from `summary=`, else the docstring's first line, else the handler
  name. Multi-line docstrings become the operation `description`.
- **Security** from registered schemes + per-route `security=` — see
  [Battle-ready](battle-ready.md#security-schemes).

Model types become `#/components/schemas/<Name>` entries referenced by
`$ref`; enums, `Optional[X]`/`X | None`, `list[X]`, `dict[K, V]`,
`datetime`/`date`/`UUID` map to their natural JSON Schema forms.
Uninferable annotations degrade to `{}` (anything) rather than failing.

```mermaid
flowchart LR
    R[Route table + type hints<br/>+ docstrings + tags] --> G[Schema generation<br/>at serve time]
    G --> J["/openapi.json"]
    J --> S["/docs Swagger UI<br/>try-it-out + Authorize"]
    J --> D["/redoc ReDoc"]
    J --> C[Your codegen / contract tests]
```

## Configuration

```python
app = darter.App(
    title="Billing API",          # info.title      (default "Darter")
    version="1.2.0",              # info.version    (default "0.1.0")
    description="…",              # info.description (default None)
    docs=True,                    # False disables schema + both UIs
    openapi_path="/openapi.json", # move the schema
    docs_path="/docs",            # move Swagger UI
    redoc_path="/redoc",          # move ReDoc, or None to disable it
)
```

With `App(prefix="/custom")` all three move under the prefix with the
rest of your routes (`/custom/docs`, `/custom/openapi.json`) — see
[Battle-ready](battle-ready.md#prefix-mounting-behind-a-proxy-root_path). A user
route registered on the same path as a docs path wins; Darter will not
shadow it.

Get the document programmatically (tests, contract checks, codegen):

```python
schema = app.openapi_schema()
assert schema["openapi"] == "3.1.0"
assert "/users/{user_id}" in schema["paths"]
```

## Honest scope

- This is schema **generation**. Request bodies *are* validated when the
  handler takes a model parameter (422 on failure — that is the
  validation feature, not the schema policing you). A handler that reads
  `await request.json()` itself is described by the schema but not
  checked against it.
- Error responses document a `default` error shape; with problem details
  enabled (the default) the wire format is RFC 7807
  `application/problem+json` — see
  [Battle-ready](battle-ready.md#problem-details-rfc-7807).
- Swagger UI / ReDoc assets load from a CDN (no vendored JS). Offline,
  the pages degrade to a note plus the raw schema link. The schema
  endpoint itself has no external dependencies.
- The docs routes are static fast-path routes: no middleware, DI or
  access log, and they reflect the route table as of serve time —
  routes registered after `app.run()` starts are not picked up.

## Common mistakes

- **Expecting `/docs` in production to be free of risk.** It publishes
  your full API surface. Disable it (`docs=False`), move it, or gate it
  at your proxy if that matters — Darter does not authenticate it.
- **Annotating nothing and expecting rich schemas.** Unannotated
  parameters document as plain query strings; model parameters and
  return annotations are where the detail comes from.
- **Treating the schema as validation.** If it must be enforced, take a
  model parameter or validate explicitly.
