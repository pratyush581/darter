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
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["Depends", "ProviderError", "Providers"]


class ProviderError(Exception):
    pass


@dataclass(frozen=True)
class Depends:
    """Marks a parameter as injected rather than taken from the request.

    Two forms:
      db: Database = Depends(Database)      # provider registered for type
      db = Depends(get_db)                  # factory callable (sync/async),
                                            # resolved per request, cached
                                            # within the request
    """

    type_: Any
    lazy: bool = False

    @property
    def is_factory(self) -> bool:
        return not isinstance(self.type_, type)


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


class Providers:
    """The DI container. One per app."""

    def __init__(self) -> None:
        self._providers: dict[type, tuple[Callable[..., Any], str]] = {}
        self._app_cache: dict[type, Any] = {}
        self.overrides: dict[type, Callable[..., Any]] = {}
        self._override_scopes: dict[type, str] = {}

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
        app-scoped instance is evicted so the override takes effect.
        """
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
        ``from __future__ import annotations`` in user code).
        """
        for type_ in (*self.overrides, *self._providers):
            if getattr(type_, "__name__", None) == name:
                return type_
        return None

    async def resolve_factory(self, factory: Callable[..., Any],
                              request_cache: dict[Any, Any]) -> Any:
        """Depends(factory): call once per request, cache by factory."""
        if factory not in request_cache:
            request_cache[factory] = await _call(factory)
        return request_cache[factory]

    async def resolve(self, type_: type, request_cache: dict[type, Any]) -> Any:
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
        if scope == "app":
            if type_ not in self._app_cache:
                self._app_cache[type_] = await _call(factory)
            return self._app_cache[type_]
        if scope == "request":
            if type_ not in request_cache:
                request_cache[type_] = await _call(factory)
            return request_cache[type_]
        return await _call(factory)

    def lazy(self, type_: type, request_cache: dict[type, Any]) -> _Lazy:
        return _Lazy(lambda: self.resolve(type_, request_cache))


async def _call(factory: Callable[..., Any]) -> Any:
    value = factory()
    if inspect.isawaitable(value):
        value = await value
    return value


def param_is_injected(param: inspect.Parameter, annotation: Any) -> tuple[bool, Depends | None]:
    """Decides how a handler parameter is sourced:
    ("injected", marker) for DI, ("plain", None) otherwise."""
    default = param.default
    if isinstance(default, Depends):
        return True, default
    if isinstance(annotation, Depends):
        return True, annotation
    return False, None
