# Dependency injection

Injection is type-hint driven. Register a provider for a type, then annotate a
handler parameter with that type (or use `darter.DI(Type)` explicitly) and the
framework resolves it before calling the handler.

```python
import darter

app = darter.App()

class Database:
    ...

class Service:
    def __init__(self, db: Database) -> None:
        self.db = db

app.provide(Database, lambda: Database(), scope="app")

@app.get("/users/{user_id}")
async def get_user(user_id: int, db: Database):
    return {"user_id": user_id, "db": type(db).__name__}
```

## Scopes

| scope | lifetime |
|---|---|
| `"app"` | one instance for the app |
| `"request"` | one instance per request (shared across the handler tree of that request) |
| `"transient"` | a new instance on every resolution |

Providers may be sync or async callables/factories.

## Explicit marker and lazy providers

`DI(Type)` is an alias for `darter.di.Depends(Type)`. It marks the parameter
as injected even when the type is not registered under its own annotation.
`lazy=True` returns an awaitable proxy; the provider runs only when the
handler first awaits it.

```python
@app.get("/lazy")
async def lazy_db(db=darter.DI(Database, lazy=True)):
    database = await db
    return {"db": type(database).__name__}
```

`DI` is also usable as the parameter default, as shown above.

## Overrides for tests

`app.override(Type, factory)` replaces a provider for this app instance
without touching the rest of the container. `app.providers.reset_overrides()`
restores the registered providers.

```python
app.override(Database, lambda: FakeDatabase())

@app.get("/check")
async def check(db: Database):
    return {"fake": isinstance(db, FakeDatabase)}
```

An unregistered type that cannot be built raises `darter.ProviderError`
(which becomes a 500 unless handled).
