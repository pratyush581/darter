"""Dependency injection: type-hint driven, param-level, with scopes.

Register a provider for a type, then annotate handler parameters with that
type and the framework resolves them:

    class Database: ...
    app.provide(Database, lambda: Database(), scope="app")

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, db: Database): ...

Scopes: "app" (one instance per app), "request" (one per request),
"transient" (resolved every time). Providers may be sync or async, and
`darter.di.Depends(T, lazy=True)` gives the handler an awaitable proxy that
only resolves when first awaited. Tests override with `app.override(T, fn)`.

Teardown + nesting (Phase 4B): a provider/factory that is a generator
or async generator yields the value; the code after the ``yield``
(finally blocks included) runs when the request finishes — on success,
on handler error, and on handler timeout — in reverse resolution
order. App-scoped generator providers tear down on app shutdown.
Factories may themselves declare parameters (``Request``, path/query/
header/cookie params, other ``Depends(...)``, provider types): nested
dependencies resolve recursively, share the per-request cache, and
circular dependencies raise ``ProviderError`` instead of recursing
forever.

    async def get_db():
        db = await connect()
        try:
            yield db
        finally:
            await db.close()

    @app.get("/users")
    async def users(db=Depends(get_db)): ...
"""

from __future__ import annotations

import contextlib
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

__all__ = ["DIContext", "Depends", "ProviderError", "Providers"]


class ProviderError(Exception):
    pass


@dataclass(frozen=True)
class Depends:
    """Marks a parameter as injected rather than taken from the request.

    Two forms:
      db: Database = Depends(Database)      # provider registered for type
      db = Depends(get_db)                  # factory callable (sync/async/
                                            # generator), resolved per
                                            # request, cached within it
    """

    type_: Any
    lazy: bool = False

    @property
    def is_factory(self) -> bool:
        return not isinstance(self.type_, type)


class DIContext:
    """Per-request DI state: the cache, the teardown stack, and the
    request/route nested factories resolve their parameters against."""

    def __init__(self, request: Any = None, route: Any = None) -> None:
        self.request = request
        self.route = route
        self.cache: dict[Any, Any] = {}
        # Per-request BackgroundTasks collection (set by App dispatch;
        # injected into handlers annotating BackgroundTasks).
        self.background_tasks: Any = None
        self.teardowns: list[Callable[[], Any]] = []
        self.resolving: list[Any] = []
        self.closed = False

    async def aclose(self) -> None:
        """Run teardowns in reverse order. A failing teardown never
        masks the response; remaining teardowns still run."""
        if self.closed:
            return
        self.closed = True
        errors: list[BaseException] = []
        while self.teardowns:
            teardown = self.teardowns.pop()
            try:
                result = teardown()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - teardown boundary
                errors.append(exc)
        if errors:
            raise ProviderError(
                f"dependency teardown failed: {errors[0]!r}") from errors[0]


def _as_context(cache_or_ctx: Any) -> DIContext:
    if isinstance(cache_or_ctx, DIContext):
        return cache_or_ctx
    # Legacy direct use: providers.resolve(T, {}) with a plain dict.
    ctx = DIContext()
    if isinstance(cache_or_ctx, dict):
        ctx.cache = cache_or_ctx
    return ctx


class _Lazy:
    """Awaitable proxy that resolves the dependency on first use."""

    __slots__ = ("_coro_factory", "_resolved", "_value")

    def __init__(self, coro_factory: Callable[[], Any]) -> None:
        self._coro_factory = coro_factory
        self._value: Any = None
        self._resolved = False

    def __await__(self):
        if self._resolved:
            return _already(self._value)
        return self._resolve().__await__()

    async def _resolve(self) -> Any:
        if not self._resolved:
            value = self._coro_factory()
            if inspect.isawaitable(value):
                value = await value
            self._value = value
            self._resolved = True
        return self._value


async def _already(value: Any) -> Any:
    return value


@dataclass
class Providers:
    """The DI container. One per app."""

    _providers: dict[type, tuple[Callable[..., Any], str]] = field(
        default_factory=dict)
    _app_cache: dict[type, Any] = field(default_factory=dict)
    overrides: dict[type, Callable[..., Any]] = field(default_factory=dict)
    _override_scopes: dict[type, str] = field(default_factory=dict)
    _app_teardowns: list[Callable[[], Any]] = field(default_factory=list)
    # Set by App: async (factory, ctx) -> kwargs for nested resolution.
    param_resolver: Callable[..., Any] | None = None

    def register(self, type_: type, factory: Callable[..., Any], scope: str = "app") -> None:
        if scope not in ("app", "request", "transient"):
            raise ProviderError(f"unknown scope: {scope!r}")
        self._providers[type_] = (factory, scope)
        self._app_cache.pop(type_, None)

    def override(self, type_: type, factory: Callable[..., Any],
                 scope: str | None = None) -> None:
        """Test seam: replace a provider for this app instance.

        The override inherits the registered provider's scope (an
        app-scoped provider stays a single shared instance when faked);
        pass ``scope`` to force a different one. With no registered
        provider, the default scope is "request". Any already-cached
        app-scoped instance is evicted so the override takes effect."""
        if scope is not None and scope not in ("app", "request", "transient"):
            raise ProviderError(f"unknown scope: {scope!r}")
        self.overrides[type_] = factory
        if scope is None:
            self._override_scopes.pop(type_, None)
        else:
            self._override_scopes[type_] = scope
        self._app_cache.pop(type_, None)

    def reset_overrides(self) -> None:
        for type_ in self.overrides:
            self._app_cache.pop(type_, None)
        self.overrides.clear()
        self._override_scopes.clear()

    def knows(self, type_: Any) -> bool:
        return type_ in self._providers or type_ in self.overrides

    def type_named(self, name: str) -> type | None:
        """Provider type with this ``__name__``, if any.

        Fallback for string annotations that get_type_hints cannot resolve
        (e.g. a class defined inside a function, under
        ``from __future__ import annotations`` in user code)."""
        for type_ in (*self.overrides, *self._providers):
            if getattr(type_, "__name__", None) == name:
                return type_
        return None

    # -- resolution ---------------------------------------------------------
    async def resolve_factory(self, factory: Callable[..., Any],
                              cache_or_ctx: Any) -> Any:
        """Depends(factory): call once per request, cache by factory."""
        ctx = _as_context(cache_or_ctx)
        key = ("factory", factory)
        if key in ctx.cache:
            return ctx.cache[key]
        value = await self._produce(factory, ctx, key, scope="request")
        ctx.cache[key] = value
        return value

    async def resolve(self, type_: type, cache_or_ctx: Any) -> Any:
        ctx = _as_context(cache_or_ctx)
        entry = self._providers.get(type_)
        factory = self.overrides.get(type_)
        if factory is not None:
            # Inherit the provider's scope unless explicitly overridden.
            scope = self._override_scopes.get(
                type_, entry[1] if entry is not None else "request")
        elif entry is not None:
            factory, scope = entry
        else:
            raise ProviderError(f"no provider registered for {type_!r}")
        key = ("type", type_)
        if scope == "app":
            if type_ not in self._app_cache:
                self._app_cache[type_] = await self._produce(
                    factory, ctx, key, scope="app")
            return self._app_cache[type_]
        if scope == "request":
            if key in ctx.cache:
                return ctx.cache[key]
            value = await self._produce(factory, ctx, key, scope="request")
            ctx.cache[key] = value
            return value
        return await self._produce(factory, ctx, key, scope="transient")

    def lazy(self, type_: type, cache_or_ctx: Any) -> _Lazy:
        ctx = _as_context(cache_or_ctx)
        return _Lazy(lambda: self.resolve(type_, ctx))

    async def _produce(self, factory: Callable[..., Any], ctx: DIContext,
                       key: Any, *, scope: str) -> Any:
        if key in ctx.resolving:
            chain = " -> ".join(_key_name(k) for k in (*ctx.resolving, key))
            raise ProviderError(f"circular dependency: {chain}")
        ctx.resolving.append(key)
        try:
            kwargs: dict[str, Any] = {}
            if self.param_resolver is not None and _factory_has_params(factory):
                kwargs = await self.param_resolver(factory, ctx)
            result = factory(**kwargs)
            teardowns = (self._app_teardowns if scope == "app"
                         else ctx.teardowns)
            if inspect.isasyncgen(result):
                value = await result.__anext__()
                teardowns.append(_asyncgen_teardown(result))
                return value
            if inspect.isgenerator(result):
                value = next(result)
                teardowns.append(_gen_teardown(result))
                return value
            if inspect.isawaitable(result):
                result = await result
            # An async callable returning a generator is unusual; support
            # it the same way rather than handing the handler a generator.
            if inspect.isasyncgen(result):
                value = await result.__anext__()
                teardowns.append(_asyncgen_teardown(result))
                return value
            if inspect.isgenerator(result):
                value = next(result)
                teardowns.append(_gen_teardown(result))
                return value
            return result
        finally:
            ctx.resolving.remove(key)

    async def aclose_app(self) -> None:
        """Tear down app-scoped generator providers (reverse order) and
        drop the app cache. Called on app shutdown."""
        errors: list[BaseException] = []
        while self._app_teardowns:
            teardown = self._app_teardowns.pop()
            try:
                result = teardown()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - teardown boundary
                errors.append(exc)
        self._app_cache.clear()
        if errors:
            raise ProviderError(
                f"app dependency teardown failed: {errors[0]!r}"
            ) from errors[0]


def _key_name(key: Any) -> str:
    _kind, target = key
    return getattr(target, "__qualname__", None) or repr(target)


def _factory_has_params(factory: Callable[..., Any]) -> bool:
    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind in (inspect.Parameter.POSITIONAL_ONLY,
                       inspect.Parameter.POSITIONAL_OR_KEYWORD,
                       inspect.Parameter.KEYWORD_ONLY)
        for param in signature.parameters.values())


def _gen_teardown(gen: Any) -> Callable[[], None]:
    def teardown() -> None:
        try:
            next(gen)
        except StopIteration:
            return
        gen.close()
        raise ProviderError("dependency generator yielded more than once")
    return teardown


def _asyncgen_teardown(agen: Any) -> Callable[[], Any]:
    async def teardown() -> None:
        try:
            await agen.__anext__()
        except StopAsyncIteration:
            return
        finally:
            with contextlib.suppress(Exception):
                await agen.aclose()
        raise ProviderError(
            "dependency async generator yielded more than once")
    return teardown


def param_is_injected(param: inspect.Parameter, annotation: Any) -> tuple[bool, Depends | None]:
    """Decides how a handler parameter is sourced:
    ("injected", marker) for DI, ("plain", None) otherwise."""
    default = param.default
    if isinstance(default, Depends):
        return True, default
    if isinstance(annotation, Depends):
        return True, annotation
    return False, None
