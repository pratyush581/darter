# Dependency injection

Dependency injection means your handler declares what it needs — a database, a service — and Darter supplies it.
You register how to build each thing once, and every handler that asks for that type receives it.

!!! tip "What this means"
    Handlers stay free of construction code and global singletons. In tests you swap the real database for a fake with one `app.override(...)` call, without touching handler code.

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

`app.provide(Type, factory)` registers a factory: any zero-argument callable, sync or async — a class, a `lambda`, or an `async def` that connects somewhere. The handler asks for it with the `darter.DI(Type)` marker as the parameter default.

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

`app.override(Type, factory)` replaces the provider until you reset it. With `scope=None` (the default) it inherits the registered provider's scope; if nothing was registered, it defaults to `"request"`. Note the reset lives on `app.providers` — there is no `app.reset_overrides()`.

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

- Resolution order per parameter: path capture → `Request` → `DI(...)` marker → provider-by-type → query value → default. So a path parameter named like your dependency still wins.
- String annotations (e.g. under `from __future__ import annotations`) are matched to providers by class `__name__` as a fallback.
- `app.providers` is the registry object (`darter.di.Providers`): `register`, `override`, `reset_overrides`, `knows(type_)`, and `async resolve(type_, request_cache)`. You rarely need it directly, but it is there for frameworks built on Darter.
- App-scoped instances are per worker process. With `workers>1` each worker builds its own pool — size pools accordingly.

## Common mistakes

- **Expecting a dependency graph.** Factories take zero arguments; there is no nested resolution. A factory that needs another service constructs or fetches it itself, as in `lambda: Service(Database())` above.
- **Expecting teardown/cleanup hooks.** There are none. If a request-scoped object holds resources, close it in the handler (e.g. `try/finally`).
- **`Annotated[Database, DI(...)]`** is not supported. Use the marker as the default value, or a bare annotation.
- **Forgetting to await a lazy dependency.** `db` is a proxy until `db = await db`; calling methods on it before awaiting will not do what you expect.
- **Using `DI(...)` with nothing registered.** That raises `ProviderError` at request time and surfaces as a `500` — register every type you inject.
