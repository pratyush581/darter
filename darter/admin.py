"""Admin page: one handler, HTML for humans, JSON for scripts, no secrets.

    from darter.admin import mount_admin

    mount_admin(app, path="/admin", providers={
        "flags": flags.snapshot,
        "audit": audit.metrics,
        "tenancy": tenancy.metrics,
    })  # token from DARTER_ADMIN_TOKEN env

    # or build the handler yourself:
    handler = make_admin_handler(app, token=..., providers={...})
    app.get("/admin")(handler)

Deny by default: with no token configured (``token=`` or the
``DARTER_ADMIN_TOKEN`` env var) every request gets a 404, and so does
a wrong/missing token — the page does not confirm it exists. The token
is accepted only via ``Authorization: Bearer <token>`` or
``X-Admin-Token`` header (never the query string, which lands in logs),
compared in constant time. ``allow_unauthenticated=True`` exists for
local dev only and is loudly named. Repeated failures from one IP are
rate-limited (429) with a bounded tracker.

Sections come from injectable providers — sync or async callables
returning JSON-able data: ``routes``, ``workers``, ``connections``,
``shedder``, ``metrics``, plus any extra keys you pass. Defaults are
derived from the app when given (route table, shedder level/busy/
limits, connection counts, this worker's pid). Provider output is
passed through audit redaction (secret-looking keys masked, Bearer/JWT
strings masked) and size-bounded before rendering; a provider that
raises renders as ``{"error": "<ExceptionType>"}`` — never its message,
which may embed credentials. Responses carry ``Cache-Control:
no-store``, a restrictive CSP, and ``X-Content-Type-Options: nosniff``;
all interpolated values are HTML-escaped.

Content negotiation: JSON when ``?format=json`` or the client accepts
``application/json`` (and not ``text/html`` first), else HTML.

Production notes: the snapshot is per-worker/per-task — behind an ALB
you see whichever task answered; ``workers`` says so and includes the
pid. On ECS inject the token from Secrets Manager as an env var,
prefer an internal ALB / security-group restriction on top (defense in
depth — the token is not a substitute for network controls), and
rotate by updating the secret + rolling the service. Nothing here
mutates state: it is a read-only window, safe to leave mounted.
"""

from __future__ import annotations

import hmac
import html
import inspect
import json
import os
import threading
import time
from collections.abc import Mapping
from typing import Any

from .audit import redact
from .http import Request, Response

__all__ = ["collect_admin_snapshot", "make_admin_handler", "mount_admin"]

_SECTIONS = ("routes", "workers", "connections", "shedder", "metrics")
_MAX_FAILURE_IPS = 1024
_FAILURE_LIMIT = 30
_FAILURE_WINDOW = 60.0
_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "content-security-policy":
        "default-src 'none'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'",
}


def _default_providers(app: Any) -> dict[str, Any]:
    def routes() -> Any:
        router = getattr(app, "router", None)
        rows = []
        for route in list(getattr(router, "routes", []))[:500]:
            rows.append({"method": getattr(route, "method", "?"),
                         "path": getattr(route, "path", "?"),
                         "name": getattr(route, "name", None)})
        return rows

    def workers() -> Any:
        return {"pid": os.getpid(), "scope": "this worker/task only",
                "note": "workers are shared-nothing; reload the page "
                        "or query each task for a fleet view"}

    def shedder() -> Any:
        shed = getattr(app, "shedder", None)
        if shed is None:
            return {"available": False}
        return {"level": shed.level, "busy": shed.busy,
                "soft_limit": shed.soft_limit, "hard_limit": shed.hard_limit}

    def connections() -> Any:
        shed = getattr(app, "shedder", None)
        return {"active": getattr(shed, "busy", None),
                "max_connections": getattr(app, "max_connections", None),
                "shed_at": getattr(app, "shed_at", None)}

    def metrics() -> Any:
        return {"title": getattr(app, "title", None),
                "version": getattr(app, "version", None),
                "env": getattr(app, "env", None)}

    return {"routes": routes, "workers": workers, "connections": connections,
            "shedder": shedder, "metrics": metrics}


async def collect_admin_snapshot(app: Any = None,
                                 providers: Mapping[str, Any] | None = None,
                                 ) -> dict[str, Any]:
    """Run providers (defaults from ``app``, overridden/extended by
    ``providers``), redact + bound every section. Never raises for a
    failing provider."""
    merged = _default_providers(app) if app is not None else {}
    if providers:
        merged.update(providers)
    ordered = [name for name in _SECTIONS if name in merged] + \
        [name for name in merged if name not in _SECTIONS]
    snapshot: dict[str, Any] = {}
    for name in ordered[:50]:  # bounded section count
        provider = merged[name]
        try:
            value = provider() if callable(provider) else provider
            if inspect.isawaitable(value):
                value = await value
            snapshot[name] = redact(value)
        except Exception as exc:  # noqa: BLE001 - provider boundary
            snapshot[name] = {"error": type(exc).__name__}
    return snapshot


def _render_html(title: str, snapshot: Mapping[str, Any]) -> str:
    sections = []
    for name, value in snapshot.items():
        body = html.escape(json.dumps(value, indent=2, default=str,
                                      sort_keys=True))
        sections.append(
            f"<section><h2>{html.escape(str(name))}</h2>"
            f"<pre>{body}</pre></section>")
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;margin:2rem;"
        "max-width:60rem}pre{background:#111;color:#eee;padding:1rem;"
        "overflow:auto;border-radius:.5rem}h2{text-transform:capitalize}"
        "</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        "<p>Read-only, per-worker snapshot. Secrets are redacted.</p>"
        + "".join(sections) + "</body></html>")


class _FailureTracker:
    """Bounded per-IP auth-failure counter with a rolling window."""

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, tuple[int, float]] = {}
        self.total_failures = 0

    def blocked(self, ip: str) -> bool:
        with self._lock:
            count, started = self._failures.get(ip, (0, 0.0))
            return count >= _FAILURE_LIMIT and \
                self._clock() - started < _FAILURE_WINDOW

    def record_failure(self, ip: str) -> None:
        now = self._clock()
        with self._lock:
            self.total_failures += 1
            count, started = self._failures.get(ip, (0, now))
            if now - started >= _FAILURE_WINDOW:
                count, started = 0, now
            if ip not in self._failures and \
                    len(self._failures) >= _MAX_FAILURE_IPS:
                self._failures.pop(next(iter(self._failures)))
            self._failures[ip] = (count + 1, started)


def make_admin_handler(app: Any = None, *, token: str | None = None,
                       token_env: str = "DARTER_ADMIN_TOKEN",
                       providers: Mapping[str, Any] | None = None,
                       title: str = "darter admin",
                       allow_unauthenticated: bool = False,
                       clock: Any = time.monotonic) -> Any:
    """Build the admin handler. Token: ``token=`` else ``$token_env``,
    read at build time (rotate = rebuild/restart, stated honestly)."""
    expected = token if token is not None else os.environ.get(token_env)
    failures = _FailureTracker(clock)

    async def admin(request: Request) -> Response:
        ip = request.client_ip or "unknown"
        if failures.blocked(ip):
            return Response.json({"error": "too many attempts"}, status=429,
                                 headers=dict(_HEADERS))
        if not allow_unauthenticated:
            presented = request.headers.get("x-admin-token") or ""
            auth = request.headers.get("authorization") or ""
            scheme, _, bearer = auth.partition(" ")
            if scheme.lower() == "bearer" and bearer.strip():
                presented = bearer.strip()
            ok = bool(expected) and bool(presented) and hmac.compare_digest(
                presented.encode(), str(expected).encode())
            if not ok:
                failures.record_failure(ip)
                # 404, not 401: do not confirm the page exists.
                return Response.json({"error": "not found"}, status=404,
                                     headers=dict(_HEADERS))
        snapshot = await collect_admin_snapshot(app, providers)
        wants_json = request.query.get("format") == "json" or (
            "application/json" in (request.headers.get("accept") or "")
            and "text/html" not in (request.headers.get("accept") or ""))
        if wants_json:
            return Response.json(snapshot, headers=dict(_HEADERS))
        return Response.html(_render_html(title, snapshot),
                             headers=dict(_HEADERS))

    admin.auth_failures = failures  # type: ignore[attr-defined]
    return admin


def mount_admin(app: Any, path: str = "/admin", **kwargs: Any) -> Any:
    """Register the admin handler as ``GET path``; returns the handler."""
    handler = make_admin_handler(app, **kwargs)
    app.get(path)(handler)
    return handler
