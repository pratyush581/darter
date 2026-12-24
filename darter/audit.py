"""Audit trail: who did what to which resource, structured + redacted.

    from darter.audit import AuditLog, AuditMiddleware, MemorySink

    audit = AuditLog(sinks=[MemorySink(maxlen=1000)])
    app.add_middleware(AuditMiddleware(audit))   # auto-audit mutations

    audit.record(actor="u42", action="invoice.refund",
                 resource="invoice:9", outcome="success",
                 metadata={"amount": 10, "api_key": "sk-..."})  # redacted

    audit.query(tenant_id="acme", outcome="failure", limit=50)

Every event carries ``actor / action / resource / tenant_id /
request_id / outcome`` (plus timestamp, id, status, duration and
bounded metadata). ``tenant_id`` defaults to the tenancy contextvar,
``request_id`` to the request/log context, so handlers only pass what
they know.

Sinks (fan-out to all of them):
- ``MemorySink(maxlen=...)``: bounded ring buffer, evictions counted;
  the queryable sink (``audit.query`` searches memory sinks).
- ``JsonlSink(path, max_bytes=...)``: append-only JSON lines with
  single-generation rotation (``path.1``) so disk use is bounded at
  ~2x ``max_bytes``. Writes are one ``write()`` under a lock.
- ``CallbackSink(fn)``: any callable — e.g. ``lambda e: print(json.dumps(e))``
  for stdout/CloudWatch, or a queue ``put``. Async callbacks are
  scheduled on the running loop; with no loop they are dropped+counted.

Secret redaction is unconditional and recursive: values under keys
matching password/secret/token/api-key/authorization/cookie/credential/
private/session become ``"***"``, and string values that look like
``Bearer ...`` or a JWT are masked anywhere. Metadata is bounded
(depth/keys/list length/string length) so one event cannot blow up a
sink. Sink failures never kill a request by default (counted in
``metrics()``); ``fail_closed=True`` re-raises for compliance setups
where losing an audit record must fail the operation.

``AuditMiddleware`` auto-audits mutating methods (POST/PUT/PATCH/
DELETE by default): action ``"POST /orders/{id}"`` (route pattern when
known, else path), resource = path, outcome success/failure/error from
the response status or raised exception, actor from
``request.state["auth"|"user"|"actor"]`` (dict ``sub``/``id``/``email``
or a plain string) or your ``actor_resolver``. Register it as outer
middleware (``app.add_middleware``) so mapped error responses are
audited too, after request-id/tenancy middleware so ids are bound.
Exclude noisy paths with ``exclude_paths`` prefixes; never put request
bodies in metadata — the middleware deliberately does not read them.

Production notes: audit state is per-process. On ECS, prefer a
CallbackSink writing JSON to stdout (CloudWatch Logs, one stream per
task — no shared-file contention across workers/tasks) or ship to your
SIEM from a queue; JsonlSink on EFS works but give each worker its own
file (``audit-{pid}.jsonl``) — concurrent appends from many processes
to one file can interleave long lines. MemorySink is for tests/admin
pages, not the record of truth: it dies with the task.
"""

from __future__ import annotations

import asyncio
import collections
import inspect
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from .errors import HTTPError
from .http import Request, Response
from .logs import current_context

__all__ = [
    "AuditEvent",
    "AuditLog",
    "AuditMiddleware",
    "CallbackSink",
    "JsonlSink",
    "MemorySink",
    "query_events",
    "redact",
]

_SENSITIVE_KEY = re.compile(
    r"password|passwd|secret|token|api[_-]?key|authorization|cookie|"
    r"credential|private|session|signature", re.IGNORECASE)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b")
_MAX_DEPTH = 4
_MAX_KEYS = 50
_MAX_ITEMS = 50
_MAX_STR = 512
_OUTCOMES = ("success", "failure", "error", "denied")


def redact(value: Any, *, _depth: int = 0) -> Any:
    """Deep-copy ``value`` with secrets masked and size bounded.

    Safe on arbitrary provider/metadata structures: unknown objects
    become a capped ``str()``, containers are truncated, never raises
    on ordinary data.
    """
    if _depth > _MAX_DEPTH:
        return "..."
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                out["..."] = f"{len(value) - _MAX_KEYS} more keys"
                break
            name = str(key)[:128]
            out[name] = "***" if _SENSITIVE_KEY.search(name) \
                else redact(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)[:_MAX_ITEMS]
        result = [redact(item, _depth=_depth + 1) for item in items]
        if len(value) > _MAX_ITEMS:
            result.append(f"... {len(value) - _MAX_ITEMS} more")
        return result
    if isinstance(value, str):
        masked = _JWT.sub("***", _BEARER.sub("Bearer ***", value))
        return masked if len(masked) <= _MAX_STR else masked[:_MAX_STR] + "..."
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact(str(value), _depth=_depth + 1)


@dataclass(frozen=True)
class AuditEvent:
    actor: str
    action: str
    resource: str
    outcome: str = "success"
    tenant_id: str | None = None
    request_id: str | None = None
    status: int | None = None
    duration_ms: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["metadata"] = dict(self.metadata)
        return data


def query_events(events: Any, *, actor: str | None = None,
                 action: str | None = None, resource: str | None = None,
                 tenant_id: str | None = None, outcome: str | None = None,
                 since: float | None = None, until: float | None = None,
                 limit: int = 100) -> list[AuditEvent]:
    """Filter events (newest first). ``action``/``resource`` match by
    prefix, the rest exactly. ``limit`` is capped at 1000."""
    limit = max(0, min(int(limit), 1000))
    matched: list[AuditEvent] = []
    for event in reversed(list(events)):
        if actor is not None and event.actor != actor:
            continue
        if action is not None and not event.action.startswith(action):
            continue
        if resource is not None and not event.resource.startswith(resource):
            continue
        if tenant_id is not None and event.tenant_id != tenant_id:
            continue
        if outcome is not None and event.outcome != outcome:
            continue
        if since is not None and event.ts < since:
            continue
        if until is not None and event.ts > until:
            continue
        matched.append(event)
        if len(matched) >= limit:
            break
    return matched


class MemorySink:
    """Bounded ring buffer; oldest events evicted, evictions counted."""

    def __init__(self, maxlen: int = 1000) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be >= 1")
        self.maxlen = maxlen
        self._events: collections.deque[AuditEvent] = collections.deque(
            maxlen=maxlen)
        self._lock = threading.Lock()
        self.evicted = 0

    def __call__(self, event: AuditEvent) -> None:
        with self._lock:
            if len(self._events) == self.maxlen:
                self.evicted += 1
            self._events.append(event)

    def events(self) -> list[AuditEvent]:
        with self._lock:
            return list(self._events)

    def query(self, **filters: Any) -> list[AuditEvent]:
        return query_events(self.events(), **filters)

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            return {"size": len(self._events), "maxlen": self.maxlen,
                    "evicted": self.evicted}


class JsonlSink:
    """Append-only JSON-lines file, rotated once at ``max_bytes``.

    ``fsync=True`` trades throughput for durability per event.
    """

    def __init__(self, path: str, *, max_bytes: int = 10 * 1024 * 1024,
                 fsync: bool = False) -> None:
        if max_bytes < 1024:
            raise ValueError("max_bytes must be >= 1024")
        self.path = path
        self.max_bytes = max_bytes
        self.fsync = fsync
        self._lock = threading.Lock()
        self.written = 0
        self.rotations = 0
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)

    def __call__(self, event: AuditEvent) -> None:
        line = json.dumps(event.to_dict(), default=str) + "\n"
        with self._lock:
            try:
                size = os.path.getsize(self.path)
            except OSError:
                size = 0
            if size and size + len(line) > self.max_bytes:
                os.replace(self.path, self.path + ".1")
                self.rotations += 1
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)
                if self.fsync:
                    handle.flush()
                    os.fsync(handle.fileno())
            self.written += 1

    def metrics(self) -> dict[str, Any]:
        return {"path": self.path, "written": self.written,
                "rotations": self.rotations, "max_bytes": self.max_bytes}


class CallbackSink:
    """Forward each event dict to a callable (sync or async)."""

    def __init__(self, fn: Any) -> None:
        self.fn = fn
        self.dropped_async = 0

    def __call__(self, event: AuditEvent) -> None:
        result = self.fn(event.to_dict())
        if inspect.isawaitable(result):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                close = getattr(result, "close", None)
                if close is not None:
                    close()
                self.dropped_async += 1
                return
            loop.create_task(result)  # type: ignore[arg-type]


class AuditLog:
    """Fan-out recorder. ``record()`` is sync and never blocks on I/O
    beyond what your sinks do — keep sinks fast or queue behind them."""

    def __init__(self, sinks: Any = None, *, fail_closed: bool = False) -> None:
        self.sinks = list(sinks) if sinks else [MemorySink()]
        self.fail_closed = fail_closed
        self._lock = threading.Lock()
        self._recorded = 0
        self._sink_errors = 0
        self._by_outcome: dict[str, int] = {name: 0 for name in _OUTCOMES}
        self._by_outcome["other"] = 0

    def record(self, *, actor: str, action: str, resource: str,
               outcome: str = "success", tenant_id: str | None = None,
               request_id: str | None = None, status: int | None = None,
               duration_ms: float | None = None,
               metadata: Mapping[str, Any] | None = None) -> AuditEvent:
        if tenant_id is None:
            from .tenancy import current_tenant_id

            tenant_id = current_tenant_id()
        if request_id is None:
            ctx_id = current_context().get("request_id")
            request_id = str(ctx_id) if ctx_id else None
        event = AuditEvent(
            actor=str(actor)[:256], action=str(action)[:256],
            resource=str(resource)[:512], outcome=str(outcome)[:32],
            tenant_id=tenant_id, request_id=request_id, status=status,
            duration_ms=duration_ms,
            metadata=redact(dict(metadata or {})))
        errors = 0
        for sink in self.sinks:
            try:
                sink(event)
            except Exception:  # noqa: BLE001 - sink boundary, counted below
                errors += 1
                if self.fail_closed:
                    with self._lock:
                        self._sink_errors += errors
                    raise
        with self._lock:
            self._recorded += 1
            self._sink_errors += errors
            key = event.outcome if event.outcome in self._by_outcome else "other"
            self._by_outcome[key] += 1
        return event

    def query(self, **filters: Any) -> list[AuditEvent]:
        """Search memory sinks (newest first); [] when none configured."""
        events: list[AuditEvent] = []
        for sink in self.sinks:
            if isinstance(sink, MemorySink):
                events.extend(sink.events())
        events.sort(key=lambda e: e.ts)
        return query_events(events, **filters)

    def metrics(self) -> dict[str, Any]:
        sinks = []
        for sink in self.sinks:
            info: dict[str, Any] = {"type": type(sink).__name__}
            metrics = getattr(sink, "metrics", None)
            if callable(metrics):
                info.update(metrics())
            sinks.append(info)
        with self._lock:
            return {"recorded": self._recorded,
                    "sink_errors": self._sink_errors,
                    "by_outcome": dict(self._by_outcome), "sinks": sinks}


def _actor_from(request: Request) -> str:
    for key in ("actor", "auth", "user"):
        value = request.state.get(key)
        if isinstance(value, Mapping):
            for field_name in ("sub", "id", "user_id", "email", "name"):
                if value.get(field_name):
                    return str(value[field_name])
        elif value:
            return str(value)
    return "anonymous"


class AuditMiddleware:
    """Auto-audit mutating requests. Outer registration recommended."""

    def __init__(self, audit: AuditLog, *,
                 methods: Any = ("POST", "PUT", "PATCH", "DELETE"),
                 exclude_paths: Any = (),
                 include_paths: Any = None,
                 actor_resolver: Any = None,
                 audit_reads: bool = False) -> None:
        self.audit = audit
        self.methods = {str(m).upper() for m in methods}
        if audit_reads:
            self.methods |= {"GET", "HEAD"}
        self.exclude_paths = tuple(exclude_paths)
        self.include_paths = tuple(include_paths) if include_paths else None
        self.actor_resolver = actor_resolver

    def _wanted(self, request: Request) -> bool:
        if request.method not in self.methods:
            return False
        if self.include_paths is not None and not any(
                request.path.startswith(p) for p in self.include_paths):
            return False
        return not any(request.path.startswith(p)
                       for p in self.exclude_paths)

    async def __call__(self, request: Request, next_call: Any) -> Response:
        if not self._wanted(request):
            return await next_call()
        started = time.monotonic()
        status: int | None = None
        outcome = "success"
        try:
            response = await next_call()
            status = response.status
            if status >= 500:
                outcome = "error"
            elif status in (401, 403):
                outcome = "denied"
            elif status >= 400:
                outcome = "failure"
            return response
        except HTTPError as exc:
            status = exc.status
            outcome = "denied" if status in (401, 403) else \
                ("error" if status >= 500 else "failure")
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            route = request.state.get("route_path") or getattr(
                getattr(request, "route", None), "path", None)
            actor = self.actor_resolver(request) if self.actor_resolver \
                else _actor_from(request)
            self.audit.record(
                actor=str(actor),
                action=f"{request.method} {route or request.path}",
                resource=request.path, outcome=outcome, status=status,
                request_id=(str(request.state["request_id"])
                            if request.state.get("request_id") else None),
                duration_ms=round((time.monotonic() - started) * 1000, 2),
                metadata={"method": request.method,
                          "client_ip": request.client_ip})
