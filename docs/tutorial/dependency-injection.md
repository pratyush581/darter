# Dependency injection

Dependency injection means your handler declares what it needs — a database, a service — and Darter supplies it.
You register how to build each thing once, and every handler that asks for that type receives it.

!!! tip "What this means"
    Handlers stay free of construction code and global singletons. In tests you swap the real database for a fake with one `app.override(...)` call, without touching handler code.

## How do I…? / Which form do I use?

Darter has two injection styles. Pick by *lifecycle* (how long the thing
lives and whether it needs cleanup), not by taste:

| I need… | Use | Why |
|---|---|---|
| One shared pool/client for the whole app | `app.provide(Database, factory, scope="app")` + `db: Database` | Built once, cached, shared |
| A fresh object per request, shared within that request | `app.provide(Service, factory, scope="request")` | Built once per request |
| A brand-new object every time it's asked for | `scope="transient"` | Never cached |
| Something that must be **closed/released** after the request (session, transaction, lock) | `darter.Depends(factory)` with a generator `yield` | Teardown runs even if the handler raises — see [Depends & validation](depends-validation.md#generator-teardown) |
| A value computed from the request (current user from a token) | `darter.Depends(get_current_user)` | The factory can take `request` and other dependencies (nesting) |
| To fake a dependency in tests | `app.override(Database, lambda: FakeDatabase())` | Swap without touching handlers; reset after |

```mermaid
flowchart LR
    subgraph once["scope=app: built once"]
        P[Pool / client]
    end
    subgraph perreq["per request"]
        S[Session via Depends<br/>yield + teardown]
        U[Current user via Depends]
    end
    H[Handler] --> P
    H --> S
    H --> U
    S --> P
```

The pattern that scales: **pools are app-scoped providers; borrowing from
the pool is a per-request `Depends` generator.**

## Basic example

```python
import darter

app = darter.App()

class Database: ...

app.provide(Database, Database, scope="app")          # or lambda / async factory

@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10, db: Database = darter.DI(Database)):
    return {"user_id": user_id, "limit": limit}
```

`app.provide(Type, factory)` registers a factory: any callable, sync or async — a class, a `lambda`, or an `async def` that connects somewhere. Factories may themselves declare parameters (nested `Depends`, `Request`, path/query values) and may be generators with teardown, at any scope — same as `Depends(factory)`. The handler asks for it with the `darter.DI(Type)` marker as the parameter default.

You can also skip the marker and rely on the annotation alone: `async def get_user(db: Database)` resolves if a provider for `Database` exists. The explicit marker is clearer, and is required for lazy injection (below).

## Scopes: how often the factory runs

| Scope | Factory runs | Use it for |
|---|---|---|
| `"app"` (default) | Once per app; the instance is cached and shared | Connection pools, clients, config-like objects |
| `"request"` | Once per request, shared across that handler's parameters | Per-request units of work, request-scoped sessions |
| `"transient"` | On every resolution | Cheap, stateless, or must-not-be-shared objects |

```python
app.provide(Service, lambda: Service(Database()), scope="request")
```

An unknown scope raises `darter.ProviderError` immediately. Re-registering a type with `provide`/`override` evicts the cached app-scoped instance, so the next request builds a fresh one.

## Lazy injection

Sometimes building the dependency is expensive and the handler may not need it. Mark it lazy and you receive an awaitable proxy instead of the instance:

```python
@app.get("/lazy")
async def lazy(db = darter.DI(Database, lazy=True)):
    db = await db
    return {"ok": True}
```

Nothing is constructed until you `await` it; the proxy resolves once and caches the result. Lazy is only available via the `DI(...)` marker, not via annotation alone.

## Overriding in tests

```python
app.override(Database, lambda: FakeDatabase())        # tests
app.providers.reset_overrides()
```

`app.override(Type, factory)` replaces the provider until you reset it. With `scope=None` (the default) it inherits the registered provider's scope; if nothing was registered, it defaults to `"request"`. Note the reset lives on `app.providers` — there is no `app.reset_overrides()`. Always reset, even when the test fails, or the fake leaks into the next test:

```python
def test_with_fake_db():
    app.override(Database, lambda: FakeDatabase())
    try:
        ...                      # drive the app with TestClient
    finally:
        app.providers.reset_overrides()
```

Overrides apply to provider/`DI(...)` injection by type. There is no
equivalent one-call override for a `Depends(factory)` function — if a
factory must be faked in tests, have it resolve through a provided type
(so `app.override` can swap that), rather than constructing the real thing
directly.

## Async factories

When building a dependency involves I/O — opening a pool, fetching a token — make the factory `async`. Darter awaits it during resolution; the handler still just receives the finished instance:

```python
async def make_database() -> Database:
    db = Database()
    await db.connect()
    return db

app.provide(Database, make_database, scope="app")
```

With `scope="app"` this runs once, on first use. Combined with `DI(Database, lazy=True)`, the connection is not even opened until a handler actually awaits the dependency.

## Advanced / internals

- Resolution order per parameter: `BackgroundTasks` → `Header()`/`Cookie()`/`Query()` marker → path capture → `Request` → `Depends`/`DI(...)` marker → body model → provider-by-type → query value → default. A marker wins even over a same-named path parameter.
- String annotations (e.g. under `from __future__ import annotations`) are matched to providers by class `__name__` as a fallback.
- `app.providers` is the registry object (`darter.di.Providers`): `register`, `override`, `reset_overrides`, `knows(type_)`, and `async resolve(type_, request_cache)`. You rarely need it directly, but it is there for frameworks built on Darter.
- App-scoped instances are per worker process. With `workers>1` each worker builds its own pool — size pools accordingly.

## Common mistakes

- **Expecting provider factories to nest.** `app.provide(...)` factories take zero arguments. Nesting and generator teardown live in `Depends(factory)` — a factory may declare its own `Depends(...)` parameters and `yield` with cleanup after it. See [Depends & validation](depends-validation.md).
- **Closing request-scoped resources by hand** when a `Depends` generator factory would do it reliably (teardown runs even when the handler raises).
- **`Annotated[Database, DI(...)]`** is not supported. Use the marker as the default value, or a bare annotation.
- **Forgetting to await a lazy dependency.** `db` is a proxy until `db = await db`; calling methods on it before awaiting will not do what you expect.
- **Using `DI(...)` with nothing registered.** Darter constructs the type directly (`Type()`) per request — handy for plain classes, surprising for expensive ones. Register a provider to control scope and construction.
