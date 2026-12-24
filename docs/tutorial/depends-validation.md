# Depends & validation

Two related pieces of handler ergonomics:

1. **`Depends(factory)`** — inject the result of a factory callable into
   a handler, with **nesting** (a factory can itself depend on other
   factories) and **generator teardown** (cleanup code after `yield`
   runs when the request finishes).
2. **Body-model validation** — annotate a parameter with a dataclass /
   TypedDict / pydantic model / msgspec Struct and Darter validates the
   JSON body into it before your handler runs, answering `422` on bad
   input.

For provider registration and scopes (`app.provide(...)`), see
[Dependency injection](dependency-injection.md); this page covers the
per-parameter forms.

!!! tip "What this means"
    `Depends` is for per-request things with a lifecycle — a database
    session you must close, a current-user lookup, a unit of work.
    Body models are for input you must not trust. Both keep handlers
    free of plumbing: declare what you need, receive it validated.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Get a DB session that always closes, even on error? | Generator factory: `yield session`, cleanup after the `yield` — [teardown](#generator-teardown) |
| Protect a route (only logged-in users)? | `user=darter.Depends(get_current_user)`; the factory raises `darter.Unauthorized` (401) when the token is missing/bad — [nesting example](#nesting-factories-that-depend-on-factories) is exactly this |
| Share one dependency between several parameters? | Nothing to do: the same factory resolves once per request and is cached |
| Build a dependency from another dependency? | Declare `Depends(...)` in the factory's own parameters — [nesting](#nesting-factories-that-depend-on-factories) |
| Read a header/cookie as a typed parameter? | `darter.Header()` / `darter.Cookie()` — [below](#header-cookie-query-injection) |
| Reject a malformed JSON body before my handler runs? | Annotate a parameter with a dataclass/TypedDict/pydantic/msgspec model — [body validation](#body-model-validation) |
| Fake a dependency in tests? | `app.override(Type, fake_factory)` for provided types — see [Dependency injection](dependency-injection.md#overriding-in-tests) |

> **Phase 4 note.** Generator teardown, nesting, and `Header()`/`Cookie()`
> injection are Phase-4 surface: snippets are syntax-checked and marked;
> plain `Depends(factory)` caching and body-model validation run on the
> current build and are executed in the docs tests.

## `Depends(factory)`: the basic form

```python
import darter

app = darter.App()

def get_db():
    return {"db": "connected"}

@app.get("/db")
async def db_info(db=darter.Depends(get_db), db2=darter.Depends(get_db)):
    return {"same": db is db2}     # True: cached within the request
```

The factory may be sync or async. Within one request, the same factory
resolves **once** and is cached — two parameters asking for
`Depends(get_db)` receive the identical object. Across requests it runs
again. (`Depends(SomeClass)` with no registered provider constructs the
class per request, same caching; `Depends(Type)` *with* a provider uses
the provider and its scope. `darter.DI(Type)` is the explicit
provider-marker form.)

## Generator teardown

Make the factory a generator (or async generator) and the code after
`yield` is your cleanup — it runs after the response, even if the
handler raised:

```python
async def get_session():
    session = await pool.acquire()
    try:
        yield session
    finally:
        await pool.release(session)     # teardown: always runs

@app.get("/items")
async def items(session=darter.Depends(get_session)):
    return {"items": await session.fetch_all()}
```

```mermaid
sequenceDiagram
    participant F as get_session factory
    participant H as Handler
    F->>F: acquire session
    F->>H: yield session
    H->>H: runs (may raise)
    H-->>F: response / exception propagates in
    F->>F: finally: release session (always)
```

Rules:

- Yield **exactly once**; the yielded value is what the handler receives.
- Teardown runs in reverse order of resolution (innermost dependency
  first), like nested `with` blocks.
- If the handler raises, teardown still runs, but the exception is
  **not** thrown into the generator: only `finally` (and code after the
  `yield`) executes — an `except` rollback branch will not fire. Put
  cleanup in `finally`.
- Sync generators work too (`def get_conn(): yield conn; conn.close()`).

This is the place for sessions, transactions, temp files, locks —
anything acquire/release shaped. App-scoped singletons (pools, clients)
still belong in `app.provide(..., scope="app")`; acquire from the pool
per request via `Depends`.

## Nesting: factories that depend on factories

A factory's own parameters can declare `Depends(...)` (and `Request`,
path/query values and providers resolve the same way as in handlers):

```python
def get_db():
    yield make_connection()

def get_repo(db=darter.Depends(get_db)):
    return Repo(db)

async def get_current_user(request, repo=darter.Depends(get_repo)):
    token = request.header("authorization")
    user = await repo.user_for_token(token)
    if user is None:
        raise darter.Unauthorized("bad token")
    return user

@app.get("/me")
async def me(user=darter.Depends(get_current_user)):
    return {"id": user.id}
```

Resolution is depth-first, cached per factory per request, and teardown
unwinds in reverse. Cycles are a programming error — a factory that
(transitively) depends on itself will not resolve; keep the graph a DAG,
which it naturally is if factories only depend on lower-level things.

```mermaid
flowchart TD
    H["handler: user = Depends(get_current_user)"] --> U[get_current_user]
    U --> R["repo = Depends(get_repo)"]
    U --> Req[request: token header]
    R --> D["db = Depends(get_db)<br/>yield + teardown"]
    D -.->|teardown last| R
```

Read it as: to build the user you need the repo, to build the repo you need
the connection. Darter walks that chain for you, once per request, and
unwinds cleanup in the opposite order — the connection closes after
everything that used it.

## Header, cookie & query injection

Headers, cookies and renamed query values are parameters too — no digging through `request`:

```python
@app.get("/me")
async def me(
    authorization: str = darter.Header(),          # required
    x_request_id: str | None = darter.Header(default=None),
    session: str | None = darter.Cookie(default=None),
    limit: int = darter.Query(10, alias="n", description="Page size"),
    tags: list[int] = darter.Query(default=None),  # ?tags=1,2,3 -> [1, 2, 3]
):
    ...
```

- The parameter name maps to the header name (`x_request_id` →
  `X-Request-Id`, underscores become hyphens, case-insensitive). Pass
  `alias="x-custom-name"` when they differ. Cookie names map verbatim.
- Values convert by annotation (`int`, `float`, `bool`, `str`), same
  rules as query parameters.
- A missing required header/cookie, or a value that fails conversion,
  is rejected before the handler runs (problem-details response — see
  [Battle-ready](battle-ready.md#problem-details-rfc-7807)).
- Header/cookie/query parameters appear in OpenAPI as
  `in: header` / `in: cookie` / `in: query`, with `description=`
  carried through. `Annotated[int, darter.Query(alias="query")] = 5`
  is the equivalent Annotated form. Marker `list[X]` comma-splits
  (`?tags=1,2,3`); a plain `list[int]` query parameter does not —
  repeated `?tag=1&tag=2` collapses to the last value.

`request.header("authorization")` and `request.cookies` still work when
you need the raw view.

## Body-model validation

Annotate a parameter with a model type and the JSON body is validated
into it:

```python
from dataclasses import dataclass

@dataclass
class Item:
    name: str
    price: float

@app.post("/items", status_code=201)   # status_code documents OpenAPI
async def create(body: Item):
    return 201, {"name": body.name, "price": body.price}
```

```bash
curl -X POST localhost:8000/items -d '{"name": "x", "price": 2}'
# 201 {"name": "x", "price": 2.0}
curl -X POST localhost:8000/items -d '{"price": "no"}'
# 422 — invalid body, readable message; handler never runs
curl -X POST localhost:8000/items -d '{}'
# 422 — missing required field
```

Supported model kinds, all without Darter depending on them:

| Model | Notes |
|---|---|
| `dataclass` | Validated via msgspec decoding into the dataclass |
| `TypedDict` | Same; handler receives a dict |
| pydantic `BaseModel` | pydantic's own validation semantics (v2 `model_validate_json`, v1 fallback) |
| msgspec `Struct` | Native msgspec decode — the fastest path |

Details worth knowing:

- An empty body where a model is expected is a `422`
  ("request body required"), never a bare `500` for bad input.
- The model also drives the OpenAPI `requestBody` schema — see
  [OpenAPI](openapi.md).
- `status_code=` on a route is OpenAPI metadata; the actual response
  status comes from your return value (`return 201, {...}`).
- Exactly one body model per handler; combine it freely with path,
  query, header/cookie and `Depends` parameters.
- This validates the *body*. Path/query/header conversion failures are
  `400`-class errors; body-model failures are `422`.

## Resolution order (per parameter)

`BackgroundTasks` → `Header()`/`Cookie()`/`Query()` marker → path
capture → `Request` injection → `Depends`/`DI` marker → body model →
provider-by-type → query value → Python default → error. Markers win
even over a same-named path parameter.

## Common mistakes

- **Yielding twice, or returning instead of yielding, in a teardown
  factory.** One `yield`, cleanup after it.
- **Expensive work in a factory that runs per request.** Cache it:
  `scope="app"` provider for singletons, `Depends` only for the
  per-request borrow.
- **Expecting `Depends` caching across requests.** It is per-request by
  design; cross-request state is a provider's job.
- **Validating by hand after `await request.json()`** when a model
  parameter would do it — and document it in OpenAPI — for free.
- **Forgetting `await` on a lazy dependency.** `DI(Type, lazy=True)`
  gives an awaitable proxy: `db = await db` before use (see
  [Dependency injection](dependency-injection.md)).
