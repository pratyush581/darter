"""Multi-tenancy: resolve the tenant per request, bind it everywhere.

    from darter.tenancy import TenantMiddleware, current_tenant, require_tenant

    tenancy = TenantMiddleware(
        tenants={"acme": {"plan": "pro"}, "globex": {"plan": "free"}},
        strategies=("header", "subdomain"),
        base_domain="example.com",
        base_config={"limits": {"rps": 100}},
    )
    app.add_middleware(tenancy)   # outer: reject unknown tenants early
    app.middleware(tenancy)       # inner: re-bind log context (see below)

    @app.get("/me")
    async def me(request):
        tenant = require_tenant()          # Tenant, or raises
        return {"tenant": tenant.id, "cfg": request.state["tenant_config"]}

Strategies, tried in the order given (first hit wins):
- ``header``: ``X-Tenant-ID`` (configurable). Only trust this behind a
  proxy/ALB that strips/sets it, or for internal/service traffic — a
  public client can send any value.
- ``subdomain``: ``acme.example.com`` with ``base_domain="example.com"``
  (without a base domain: first label of a 3+-label host, ``www`` ignored).
- ``path``: first segment after ``path_prefix`` (default ``/t/``), so
  ``/t/acme/orders`` -> ``acme``. Routes must include the prefix
  (``@app.get("/t/{tenant}/orders")``); routing happens before
  middleware, so the prefix cannot be stripped for you.
- ``jwt``: a claim (default ``tenant_id``) from, in order: claims an
  upstream auth step already verified into ``request.state["auth"]``
  (dict), a ``jwt_verifier(token) -> claims`` callable you supply
  (sync or async — signature verification is yours), or — only with
  explicit ``allow_unverified_jwt=True`` — the raw payload of the
  ``Authorization: Bearer`` token. Unverified claims are forgeable;
  that switch exists for gateways that already verified the token.

Unknown/missing tenant handling is configurable per case
(``on_unknown`` / ``on_missing``): ``"reject"`` (default; 404 so tenant
existence is not leaked, ``reject_status=`` to change), ``"allow"``
(pass through with an ad-hoc Tenant, empty overlay), ``"default"``
(fall back to ``default_tenant``), ``"anonymous"`` (pass through with
no tenant; ``require_tenant()`` then raises). With ``tenants=None``
there is no registry and every well-formed id is accepted.

The resolved tenant lives in a contextvar (``current_tenant()``,
isolated between concurrent requests, inherited by spawned tasks),
``request.state["tenant" | "tenant_id" | "tenant_config"]``, and the
structured-log context as ``tenant_id``. Log-binding caveat: dispatch
resets the log context after *outer* middleware runs, so register the
same instance as inner middleware too (``app.middleware(tenancy)``,
idempotent — resolution is cached on the request) if handler log lines
must carry ``tenant_id``. Inner-only also works; rejection then happens
after security/validation instead of before.

Per-tenant config: ``base_config`` deep-merged under the tenant's dict
(nested dicts merge, everything else replaces; inputs never mutated).
Read the merged overlay from ``request.state["tenant_config"]`` or
``tenant_config()`` inside a request.

Production notes: state is per-process (registry/config in memory,
metrics per worker — aggregate in your metrics pipeline, not here).
On ECS behind an ALB: subdomain tenancy needs a wildcard ACM cert +
Route 53 alias; header tenancy needs the ALB/listener rule (or your
gateway) to overwrite the header so clients cannot spoof it. Tenant
ids are validated (``[a-z0-9][a-z0-9_-]{0,63}``, lower-cased) and the
registry is capped (``max_tenants``) so a bad config cannot grow
memory unboundedly.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import inspect
import json
import re
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .config import deep_merge
from .errors import Forbidden, HTTPError, error_response
from .http import Request, Response
from .logs import current_context, set_context

__all__ = [
    "Tenant",
    "TenantMiddleware",
    "current_tenant",
    "current_tenant_id",
    "require_tenant",
    "tenant_config",
    "tenant_context",
]

_TENANT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_STRATEGIES = ("header", "subdomain", "path", "jwt")
_POLICIES = ("reject", "allow", "default", "anonymous")


@dataclass(frozen=True)
class Tenant:
    """One tenant: id plus its config overlay (never mutated in place)."""

    id: str
    config: Mapping[str, Any] = field(default_factory=dict)
    source: str = "registry"  # strategy that resolved it, or registry/default

    def config_for(self, base: Mapping[str, Any] | None) -> dict[str, Any]:
        """``base`` deep-merged under this tenant's overlay (a copy)."""
        return deep_merge(dict(base or {}), dict(self.config))


_CURRENT: contextvars.ContextVar[Tenant | None] = contextvars.ContextVar(
    "darter_tenant", default=None)
_CURRENT_CONFIG: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "darter_tenant_config", default={})


def current_tenant() -> Tenant | None:
    """Tenant bound to this request/task flow, or None."""
    return _CURRENT.get()


def current_tenant_id() -> str | None:
    tenant = _CURRENT.get()
    return tenant.id if tenant else None


def tenant_config() -> dict[str, Any]:
    """Merged per-tenant config overlay for this flow (a copy)."""
    return deep_merge({}, _CURRENT_CONFIG.get())


def require_tenant(allowed: Any = None) -> Tenant:
    """Current tenant, or raise: 400 when none is bound, 403 when the
    tenant is not in ``allowed`` (iterable of ids)."""
    tenant = _CURRENT.get()
    if tenant is None:
        raise HTTPError("tenant required", status=400)
    if allowed is not None and tenant.id not in set(allowed):
        raise Forbidden("tenant not allowed here")
    return tenant


@contextlib.contextmanager
def tenant_context(tenant: Tenant | str,
                   config: Mapping[str, Any] | None = None) -> Iterator[Tenant]:
    """Bind a tenant for a block (background jobs, tests, scripts).

    Also binds ``tenant_id`` into the log context; both are restored
    on exit, including on exception.
    """
    bound = tenant if isinstance(tenant, Tenant) else Tenant(str(tenant))
    merged = bound.config_for(config)
    token = _CURRENT.set(bound)
    cfg_token = _CURRENT_CONFIG.set(merged)
    log_before = current_context()
    set_context({**log_before, "tenant_id": bound.id})
    try:
        yield bound
    finally:
        _CURRENT.reset(token)
        _CURRENT_CONFIG.reset(cfg_token)
        set_context(log_before)


def _normalize(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip().lower()
    return candidate if _TENANT_ID.fullmatch(candidate) else None


class TenantMiddleware:
    """``async mw(request, next_call)`` resolving + binding the tenant."""

    def __init__(
        self,
        tenants: Mapping[str, Any] | Any = None,
        *,
        strategies: Any = ("header",),
        header: str = "x-tenant-id",
        base_domain: str | None = None,
        path_prefix: str = "/t/",
        jwt_claim: str = "tenant_id",
        jwt_verifier: Any = None,
        allow_unverified_jwt: bool = False,
        base_config: Mapping[str, Any] | None = None,
        default_tenant: str | None = None,
        on_unknown: str = "reject",
        on_missing: str = "reject",
        reject_status: int = 404,
        exempt_paths: Any = (),
        echo_header: bool = False,
        max_tenants: int = 10_000,
    ) -> None:
        strategies = tuple(strategies)
        bad = [s for s in strategies if s not in _STRATEGIES]
        if bad or not strategies:
            raise ValueError(f"strategies must be a non-empty subset of "
                             f"{_STRATEGIES}, got {strategies!r}")
        for name, policy in (("on_unknown", on_unknown),
                             ("on_missing", on_missing)):
            if policy not in _POLICIES:
                raise ValueError(f"{name} must be one of {_POLICIES}")
            if policy == "default" and not default_tenant:
                raise ValueError(f"{name}='default' needs default_tenant=")
        if max_tenants < 1:
            raise ValueError("max_tenants must be >= 1")
        self.strategies = strategies
        self.header = header.lower()
        self.base_domain = base_domain.lower().strip(".") if base_domain else None
        self.path_prefix = path_prefix if path_prefix.endswith("/") \
            else path_prefix + "/"
        self.jwt_claim = jwt_claim
        self.jwt_verifier = jwt_verifier
        self.allow_unverified_jwt = allow_unverified_jwt
        self.base_config = dict(base_config or {})
        self.default_tenant = _normalize(default_tenant) if default_tenant else None
        if default_tenant and self.default_tenant is None:
            raise ValueError(f"invalid default_tenant: {default_tenant!r}")
        self.on_unknown = on_unknown
        self.on_missing = on_missing
        self.reject_status = reject_status
        self.exempt_paths = tuple(exempt_paths)
        self.echo_header = echo_header
        self._registry: dict[str, Tenant] | None = None
        if tenants is not None:
            items = tenants.items() if isinstance(tenants, Mapping) \
                else ((t.id, t.config) if isinstance(t, Tenant) else (t, {})
                      for t in tenants)
            registry: dict[str, Tenant] = {}
            for raw_id, cfg in items:
                tenant_id = _normalize(raw_id)
                if tenant_id is None:
                    raise ValueError(f"invalid tenant id: {raw_id!r}")
                if len(registry) >= max_tenants:
                    raise ValueError(f"tenant registry exceeds max_tenants="
                                     f"{max_tenants}")
                if isinstance(cfg, Tenant):
                    registry[tenant_id] = Tenant(tenant_id, dict(cfg.config))
                elif isinstance(cfg, Mapping):
                    registry[tenant_id] = Tenant(tenant_id, dict(cfg))
                elif cfg is None:
                    registry[tenant_id] = Tenant(tenant_id)
                else:
                    raise TypeError(f"tenant {tenant_id!r} config must be a "
                                    f"mapping, got {type(cfg).__name__}")
            self._registry = registry
        self._lock = threading.Lock()
        self._metrics: dict[str, int] = {"resolved": 0, "rejected": 0,
                                         "anonymous": 0, "exempt": 0}
        self._by_source: dict[str, int] = {s: 0 for s in _STRATEGIES}

    # -- resolution ---------------------------------------------------------
    async def _candidate(self, request: Request) -> tuple[str | None, str | None]:
        """(raw tenant id, strategy) — first strategy that yields a value."""
        for strategy in self.strategies:
            value: Any = None
            if strategy == "header":
                value = request.headers.get(self.header)
            elif strategy == "subdomain":
                value = self._from_subdomain(request)
            elif strategy == "path":
                if request.path.startswith(self.path_prefix):
                    value = request.path[len(self.path_prefix):].split("/", 1)[0]
            elif strategy == "jwt":
                value = await self._from_jwt(request)
            if value is not None and str(value).strip():
                return str(value), strategy
        return None, None

    def _from_subdomain(self, request: Request) -> str | None:
        host = (request.host or "").split(":")[0].strip().lower().rstrip(".")
        if not host or host.replace(".", "").isdigit():  # bare IP
            return None
        if self.base_domain:
            suffix = "." + self.base_domain
            if host.endswith(suffix):
                label = host[:-len(suffix)]
                return label if label and "." not in label else None
            return None
        labels = host.split(".")
        if len(labels) >= 3 and labels[0] != "www":
            return labels[0]
        return None

    async def _from_jwt(self, request: Request) -> Any:
        # 1. Claims already verified upstream (security dependency etc.).
        for key in ("auth", "claims", "jwt_claims"):
            claims = request.state.get(key)
            if isinstance(claims, Mapping) and claims.get(self.jwt_claim):
                return claims[self.jwt_claim]
        auth = request.headers.get("authorization") or ""
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        token = token.strip()
        # 2. Caller-supplied verifier (signature checks live there).
        if self.jwt_verifier is not None:
            try:
                claims = self.jwt_verifier(token)
                if inspect.isawaitable(claims):
                    claims = await claims
            except Exception:  # noqa: BLE001 - bad token = no tenant claim
                return None
            if isinstance(claims, Mapping):
                return claims.get(self.jwt_claim)
            return None
        # 3. Explicit opt-in only: unverified payload (gateway verified it).
        if self.allow_unverified_jwt:
            parts = token.split(".")
            if len(parts) != 3:
                return None
            try:
                payload = parts[1] + "=" * (-len(parts[1]) % 4)
                claims = json.loads(base64.urlsafe_b64decode(payload))
            except Exception:  # noqa: BLE001 - malformed token = no claim
                return None
            if isinstance(claims, Mapping):
                return claims.get(self.jwt_claim)
        return None

    def _apply_policy(self, policy: str, raw: str | None,
                      source: str | None) -> Tenant | None:
        if policy == "anonymous":
            return None
        if policy == "default":
            assert self.default_tenant is not None
            base = (self._registry or {}).get(self.default_tenant)
            cfg = dict(base.config) if base else {}
            return Tenant(self.default_tenant, cfg, source="default")
        if policy == "allow" and raw is not None:
            tenant_id = _normalize(raw)
            if tenant_id is not None:
                return Tenant(tenant_id, {}, source=source or "allow")
        # reject (and allow-with-malformed-id): do not leak existence.
        raise HTTPError("unknown tenant", status=self.reject_status)

    async def resolve(self, request: Request) -> Tenant | None:
        """Resolve without binding (raises HTTPError on reject policy)."""
        raw, source = await self._candidate(request)
        if raw is None:
            return self._apply_policy(self.on_missing, None, None)
        tenant_id = _normalize(raw)
        if tenant_id is None:
            return self._apply_policy(self.on_unknown, raw, source)
        if self._registry is None:
            return Tenant(tenant_id, {}, source=source or "open")
        known = self._registry.get(tenant_id)
        if known is not None:
            return Tenant(known.id, dict(known.config), source=source or "registry")
        return self._apply_policy(self.on_unknown, raw, source)

    # -- middleware ---------------------------------------------------------
    async def __call__(self, request: Request, next_call: Any) -> Response:
        if any(request.path == p or request.path.startswith(p.rstrip("/") + "/")
               for p in self.exempt_paths):
            self._bump("exempt")
            return await next_call()
        cached = request.state.get("_darter_tenant_resolved")
        if cached is not None:
            tenant, merged = cached  # outer already resolved; re-bind only
        else:
            try:
                tenant = await self.resolve(request)
            except HTTPError as exc:
                self._bump("rejected")
                # Return, don't raise: outer middleware sits outside the
                # dispatch core's error mapping, so a raise here would
                # surface as a 500 instead of the intended status.
                return error_response(exc.status, exc.message,
                                      instance=request.path)
            merged = tenant.config_for(self.base_config) if tenant else \
                deep_merge({}, self.base_config)
            request.state["_darter_tenant_resolved"] = (tenant, merged)
            if tenant is not None:
                self._bump("resolved", tenant.source)
            else:
                self._bump("anonymous")
        request.state["tenant"] = tenant
        request.state["tenant_id"] = tenant.id if tenant else None
        request.state["tenant_config"] = merged
        log_before = current_context()
        if tenant is not None:
            set_context({**log_before, "tenant_id": tenant.id})
        token = _CURRENT.set(tenant)
        cfg_token = _CURRENT_CONFIG.set(merged)
        try:
            response = await next_call()
        finally:
            _CURRENT.reset(token)
            _CURRENT_CONFIG.reset(cfg_token)
            set_context(log_before)
        if self.echo_header and tenant is not None:
            response.headers = [(k, v) for k, v in response.headers
                                if k.lower() != self.header]
            response.headers.append((self.header, tenant.id))
        return response

    def _bump(self, key: str, source: str | None = None) -> None:
        with self._lock:
            self._metrics[key] += 1
            if source in self._by_source:
                self._by_source[source] += 1

    def metrics(self) -> dict[str, Any]:
        """Per-process counters (aggregate across workers externally)."""
        with self._lock:
            return {**self._metrics, "by_source": dict(self._by_source),
                    "tenants_registered": len(self._registry or {})}
