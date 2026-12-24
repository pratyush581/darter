"""Kernel primitives: token-bucket rate limiting, idempotency keys,
response/value caching with single-flight.

Rust-backed when ``darter._core`` is installed (sharded counters in
``crates/darter-core/src/kernel.rs``), pure-Python with identical
semantics otherwise. ``backend="python"`` forces the fallback (tests,
deterministic clocks); ``backend="rust"`` fails loudly if the wheel is
missing instead of silently degrading.

Multi-worker honesty: every store here is **per worker process**.
With ``workers=N`` the effective rate limit is N x the configured
limit (kernel-balanced, unevenly), an idempotency key that lands on a
different worker re-executes, and caches are per-worker. For a hard
global guarantee, pass a shared ``store=`` implementing the same
protocol (``try_acquire`` / ``begin``+``complete``+``abort`` /
``get``+``put``) backed by Redis/a database with atomic operations —
the middleware and decorator do not care which store they get.

Register middleware the usual way (outermost-first)::

    from darter.kernel import (TokenBucketMiddleware,
                               IdempotencyMiddleware, cache,
                               api_key_key, tenant_key)

    app.add_middleware(TokenBucketMiddleware(100, window=60,
                                             key=api_key_key()))
    app.add_middleware(IdempotencyMiddleware(ttl=86_400))

    @app.get("/report")
    @cache(ttl=60, swr=30, vary=("accept-language",))
    async def report(request): ...
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import math
import pickle  # noqa: S403 - only for own-process values, see cache()
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .errors import problem_body
from .http import Request, Response

__all__ = [
    "Decision",
    "IdempotencyMiddleware",
    "IdempotencyStore",
    "KernelRateLimitMiddleware",
    "TokenBucketMiddleware",
    "TokenBucketRateLimiter",
    "api_key_key",
    "cache",
    "composite_key",
    "header_key",
    "ip_key",
    "kernel_backend",
    "tenant_key",
    "user_key",
]

try:  # Rust kernel classes; absent on the pure-Python engine.
    from . import _core as _rust_core  # type: ignore[attr-defined]

    _KernelRateLimiter: Any = getattr(_rust_core, "KernelRateLimiter", None)
    _KernelIdempotencyStore: Any = getattr(
        _rust_core, "KernelIdempotencyStore", None)
    _KernelCache: Any = getattr(_rust_core, "KernelCache", None)
except Exception:  # noqa: BLE001 - any import failure means fallback
    _KernelRateLimiter = _KernelIdempotencyStore = _KernelCache = None


def kernel_backend() -> str:
    """``"rust"`` when the Rust kernel classes are importable."""
    return "rust" if _KernelRateLimiter is not None else "python"


def _pick_backend(backend: str, rust_cls: Any, clock: Any) -> str:
    if backend not in ("auto", "rust", "python"):
        raise ValueError(f"backend must be auto/rust/python: {backend!r}")
    if clock is not None and backend == "rust":
        raise ValueError("a custom clock requires backend='python' "
                         "(the Rust store owns its monotonic clock)")
    if backend == "python" or clock is not None:
        return "python"
    if rust_cls is None:
        if backend == "rust":
            raise RuntimeError(
                "backend='rust' but darter._core kernel classes are not "
                "installed; build the wheel (maturin develop) or use "
                "backend='auto'/'python'")
        return "python"
    return "rust"


def _set_header(response: Response, name: str, value: str) -> None:
    response.headers = [(k, v) for k, v in response.headers
                        if k.lower() != name.lower()]
    response.headers.append((name, value))


def _problem(request: Request, status: int, detail: str,
             headers: dict[str, str] | None = None,
             extensions: dict[str, Any] | None = None) -> Response:
    if getattr(request.app, "problem_details", True):
        return Response.json(
            problem_body(status, detail=detail, instance=request.path,
                         extensions=extensions),
            status=status, headers=headers,
            content_type="application/problem+json")
    return Response.json({"error": detail}, status=status, headers=headers)


# ---------------------------------------------------------------------------
# Key extractors: request -> str | None (None falls through to the next)
# ---------------------------------------------------------------------------

def ip_key() -> Callable[[Request], str | None]:
    """Client IP (``request.client_ip`` honours trusted proxy hops)."""
    def extract(request: Request) -> str | None:
        ip = request.client_ip
        return f"ip:{ip}" if ip else None
    return extract


def header_key(name: str, *, prefix: str | None = None,
               hash_value: bool = False) -> Callable[[Request], str | None]:
    """A header value, namespaced. ``hash_value`` for secret headers."""
    label = prefix or name.lower()

    def extract(request: Request) -> str | None:
        value = request.headers.get(name)
        if not value:
            return None
        if hash_value:
            value = hashlib.sha256(value.encode()).hexdigest()[:16]
        return f"{label}:{value}"
    return extract


def api_key_key(header: str = "x-api-key") -> Callable[[Request], str | None]:
    """API key header, hashed so raw keys never sit in store keys,
    metrics, or logs."""
    return header_key(header, prefix="api-key", hash_value=True)


def _state_or_header(state_key: str, header: str | None,
                     prefix: str) -> Callable[[Request], str | None]:
    def extract(request: Request) -> str | None:
        value = request.state.get(state_key)
        if value:
            return f"{prefix}:{value}"
        if header:
            value = request.headers.get(header)
            if value:
                return f"{prefix}:{value}"
        return None
    return extract


def tenant_key(header: str | None = "x-tenant-id",
               state_key: str = "tenant_id",
               ) -> Callable[[Request], str | None]:
    """Tenant from ``request.state`` (set by auth) or a header.
    Trust a tenant header only behind a gateway that sets/strips it."""
    return _state_or_header(state_key, header, "tenant")


def user_key(header: str | None = "x-user-id",
             state_key: str = "user_id",
             ) -> Callable[[Request], str | None]:
    """User from ``request.state`` (set by auth) or a header."""
    return _state_or_header(state_key, header, "user")


def composite_key(*extractors: Callable[[Request], str | None],
                  ) -> Callable[[Request], str | None]:
    """Join several extractors (e.g. tenant + user); None if any is
    missing, so the chain can fall through to a coarser key."""
    def extract(request: Request) -> str | None:
        parts = [extractor(request) for extractor in extractors]
        if any(part is None for part in parts):
            return None
        return "|".join(str(part) for part in parts)
    return extract


def _resolve_key(spec: Any, request: Request) -> str:
    """key spec: None (IP), header name, extractor, or list of
    extractors tried in order; IP is always the final fallback."""
    if spec is None:
        extractors: list[Any] = [ip_key()]
    elif isinstance(spec, str):
        extractors = [header_key(spec), ip_key()]
    elif isinstance(spec, (list, tuple)):
        extractors = [*spec, ip_key()]
    else:
        extractors = [spec, ip_key()]
    for extractor in extractors:
        value = extractor(request)
        if value:
            return str(value)
    return "ip:unknown"


# ---------------------------------------------------------------------------
# Token bucket
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    allowed: bool
    remaining: int
    retry_after: float  # seconds until cost tokens available (0 if allowed)
    reset_after: float  # seconds until bucket full again
    limit: int
    capacity: float


class _PyTokenBucket:
    """Sharded Python twin of the Rust limiter (identical semantics)."""

    def __init__(self, capacity: float, refill: float, max_keys: int,
                 shards: int, clock: Callable[[], float]) -> None:
        self.capacity = capacity
        self.refill = refill
        self.clock = clock
        self.max_per_shard = max(1, math.ceil(max_keys / max(1, shards)))
        self._shards: list[tuple[threading.Lock, dict[str, list[float]]]] = [
            (threading.Lock(), {}) for _ in range(max(1, shards))]
        self._allowed = self._rejected = self._evicted = 0
        self._metrics_lock = threading.Lock()

    def _shard(self, key: str) -> tuple[threading.Lock, dict[str, list[float]]]:
        digest = hashlib.blake2b(key.encode(), digest_size=8).digest()
        return self._shards[int.from_bytes(digest, "little")
                             % len(self._shards)]

    def try_acquire(self, key: str, cost: float = 1.0) -> tuple[bool, int, float, float]:
        now = self.clock()
        lock, buckets = self._shard(key)
        with lock:
            if key not in buckets and len(buckets) >= self.max_per_shard:
                self._evict(buckets, now)
            bucket = buckets.setdefault(key, [self.capacity, now])
            tokens = min(self.capacity,
                         bucket[0] + max(0.0, now - bucket[1]) * self.refill)
            bucket[1] = now
            if tokens >= cost:
                bucket[0] = tokens - cost
                result = (True, int(bucket[0]), 0.0,
                          (self.capacity - bucket[0]) / self.refill)
            else:
                bucket[0] = tokens
                result = (False, int(tokens),
                          (min(cost, self.capacity) - tokens) / self.refill,
                          (self.capacity - tokens) / self.refill)
        with self._metrics_lock:
            if result[0]:
                self._allowed += 1
            else:
                self._rejected += 1
        return result

    def _evict(self, buckets: dict[str, list[float]], now: float) -> None:
        for key, (tokens, seen) in list(buckets.items()):
            if tokens + max(0.0, now - seen) * self.refill >= self.capacity:
                del buckets[key]
                break
        else:
            oldest = min(buckets, key=lambda k: buckets[k][1])
            del buckets[oldest]
        with self._metrics_lock:
            self._evicted += 1

    def metrics(self) -> dict[str, int]:
        keys = 0
        for lock, buckets in self._shards:
            with lock:
                keys += len(buckets)
        with self._metrics_lock:
            return {"allowed": self._allowed, "rejected": self._rejected,
                    "evicted": self._evicted, "keys": keys}

    def __len__(self) -> int:
        return self.metrics()["keys"]


class TokenBucketRateLimiter:
    """Token bucket: ``limit`` per ``window`` seconds, refilled
    continuously, bursting to ``burst`` (default ``limit``).
    ``refill_per_sec`` overrides ``limit / window``. Bounded to
    ``max_keys`` buckets (full/idle evicted first, then oldest-seen),
    so key churn cannot grow memory without limit.

    This is also the shared-store protocol: a Redis-backed store only
    needs ``try_acquire(key, cost) -> Decision`` and ``metrics()``.
    """

    def __init__(self, limit: int, window: float = 60.0, *,
                 burst: int | None = None,
                 refill_per_sec: float | None = None,
                 max_keys: int = 10_000, shards: int = 16,
                 backend: str = "auto",
                 clock: Callable[[], float] | None = None) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if window <= 0:
            raise ValueError("window must be > 0")
        if burst is not None and burst < 1:
            raise ValueError("burst must be >= 1")
        if refill_per_sec is not None and refill_per_sec <= 0:
            raise ValueError("refill_per_sec must be > 0")
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self.limit = limit
        self.window = float(window)
        self.capacity = float(burst if burst is not None else limit)
        self.refill_per_sec = refill_per_sec or limit / float(window)
        self.backend = _pick_backend(backend, _KernelRateLimiter, clock)
        if self.backend == "rust":
            self._store: Any = _KernelRateLimiter(
                self.capacity, self.refill_per_sec, max_keys, shards)
        else:
            self._store = _PyTokenBucket(
                self.capacity, self.refill_per_sec, max_keys, shards,
                clock or time.monotonic)

    def try_acquire(self, key: str, cost: float = 1.0) -> Decision:
        if cost < 0:
            raise ValueError("cost must be >= 0")
        allowed, remaining, retry_after, reset_after = \
            self._store.try_acquire(key, float(cost))
        return Decision(bool(allowed), int(remaining), float(retry_after),
                        float(reset_after), self.limit, self.capacity)

    def metrics(self) -> dict[str, int]:
        return dict(self._store.metrics())

    def __len__(self) -> int:
        return int(self._store.metrics()["keys"])


class TokenBucketMiddleware:
    """429 + ``Retry-After`` + ``RateLimit-*`` (and ``X-RateLimit-*``)
    headers when a key's bucket is empty; headers also on allowed
    responses. ``key``: extractor / header name / list of extractors
    (IP fallback). ``cost``: int or ``request -> float`` for expensive
    routes. Health paths excluded by default. Per-worker (see module
    docstring); pass ``store=`` for a shared backend."""

    def __init__(self, limit: int, window: float = 60.0, *,
                 burst: int | None = None,
                 refill_per_sec: float | None = None,
                 key: Any = None, cost: Any = 1,
                 max_keys: int = 10_000, shards: int = 16,
                 backend: str = "auto",
                 clock: Callable[[], float] | None = None,
                 store: Any = None,
                 exclude_paths: Any = ("/healthz", "/readyz")) -> None:
        self.limiter = store or TokenBucketRateLimiter(
            limit, window, burst=burst, refill_per_sec=refill_per_sec,
            max_keys=max_keys, shards=shards, backend=backend, clock=clock)
        self.limit = limit
        self.key = key
        self.cost = cost
        self.exclude_paths = tuple(exclude_paths or ())

    @property
    def backend(self) -> str:
        return getattr(self.limiter, "backend", "shared")

    def metrics(self) -> dict[str, int]:
        return self.limiter.metrics()

    async def __call__(self, request: Request, next_call: Any) -> Response:
        if any(request.path == path or request.path.endswith(path)
               for path in self.exclude_paths):
            return await next_call()
        cost = float(self.cost(request) if callable(self.cost) else self.cost)
        decision = self.limiter.try_acquire(
            _resolve_key(self.key, request), cost)
        reset = max(0, math.ceil(decision.reset_after))
        headers = {
            "ratelimit-limit": str(self.limit),
            "ratelimit-remaining": str(decision.remaining),
            "ratelimit-reset": str(reset),
            "x-ratelimit-limit": str(self.limit),
            "x-ratelimit-remaining": str(decision.remaining),
            "x-ratelimit-reset": str(int(time.time()) + reset),
        }
        if not decision.allowed:
            retry_after = max(1, math.ceil(decision.retry_after))
            headers["retry-after"] = str(retry_after)
            return _problem(request, 429, "rate limit exceeded",
                            headers=headers,
                            extensions={"retry_after": retry_after})
        response = await next_call()
        for name, value in headers.items():
            _set_header(response, name, value)
        return response


#: Alias matching the existing middleware's name.
KernelRateLimitMiddleware = TokenBucketMiddleware


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

class _PyIdempotencyStore:
    """Python twin of the Rust store (identical semantics)."""

    def __init__(self, ttl: float, in_flight_ttl: float,
                 max_entries: int, max_body_bytes: int,
                 clock: Callable[[], float]) -> None:
        self.ttl, self.in_flight_ttl = ttl, in_flight_ttl
        self.max_entries, self.max_body_bytes = max_entries, max_body_bytes
        self.clock = clock
        self._lock = threading.Lock()
        # key -> [fingerprint, state, seq]; state ("in_flight", since) |
        # ("complete", status, headers, body, expires)
        self._entries: dict[str, list[Any]] = {}
        self._seq = 0
        self._counts = dict.fromkeys(
            ("leader", "replayed", "in_flight", "mismatch", "stored",
             "not_stored", "expired", "evicted"), 0)

    def _expired(self, entry: list[Any], now: float) -> bool:
        state = entry[1]
        if state[0] == "in_flight":
            return now - state[1] >= self.in_flight_ttl
        return now >= state[4]

    def begin(self, key: str, fingerprint: str) -> tuple[str, Any]:
        now = self.clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if self._expired(entry, now):
                    del self._entries[key]
                    self._counts["expired"] += 1
                elif entry[0] != fingerprint:
                    self._counts["mismatch"] += 1
                    return "mismatch", None
                elif entry[1][0] == "in_flight":
                    self._counts["in_flight"] += 1
                    return "in_flight", None
                else:
                    self._counts["replayed"] += 1
                    _, status, headers, body, _exp = entry[1]
                    return "replay", (status, list(headers), bytes(body))
            if len(self._entries) >= self.max_entries:
                self._make_room(now)
            self._seq += 1
            self._entries[key] = [fingerprint, ("in_flight", now), self._seq]
            self._counts["leader"] += 1
            return "leader", None

    def _make_room(self, now: float) -> None:
        for key in [k for k, e in self._entries.items()
                    if self._expired(e, now)]:
            del self._entries[key]
            self._counts["expired"] += 1
        while len(self._entries) >= self.max_entries:
            complete = [(e[2], k) for k, e in self._entries.items()
                        if e[1][0] == "complete"]
            if not complete:
                break  # all in-flight: admit (bounded by concurrency)
            del self._entries[min(complete)[1]]
            self._counts["evicted"] += 1

    def complete(self, key: str, fingerprint: str, status: int,
                 headers: list[tuple[str, str]], body: bytes) -> bool:
        now = self.clock()
        with self._lock:
            entry = self._entries.get(key)
            ours = (entry is not None and entry[0] == fingerprint
                    and entry[1][0] == "in_flight")
            if not ours or len(body) > self.max_body_bytes:
                if ours:
                    del self._entries[key]
                self._counts["not_stored"] += 1
                return False
            self._seq += 1
            self._entries[key] = [
                fingerprint,
                ("complete", status, list(headers), bytes(body),
                 now + self.ttl),
                self._seq]
            self._counts["stored"] += 1
            return True

    def abort(self, key: str, fingerprint: str) -> None:
        with self._lock:
            entry = self._entries.get(key)
            if (entry is not None and entry[0] == fingerprint
                    and entry[1][0] == "in_flight"):
                del self._entries[key]

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {**self._counts, "entries": len(self._entries)}


class IdempotencyStore:
    """Bounded store behind :class:`IdempotencyMiddleware`; also the
    shared-store protocol (``begin``/``complete``/``abort``/``metrics``
    with the same outcome strings) for a Redis/DB implementation,
    where ``begin`` must be atomic (e.g. ``SET NX`` + fingerprint)."""

    def __init__(self, ttl: float = 86_400.0, *,
                 in_flight_ttl: float = 60.0,
                 max_entries: int = 10_000,
                 max_body_bytes: int = 1_048_576,
                 backend: str = "auto",
                 clock: Callable[[], float] | None = None) -> None:
        if ttl <= 0 or in_flight_ttl <= 0 or max_entries < 1:
            raise ValueError("ttl/in_flight_ttl > 0, max_entries >= 1")
        self.backend = _pick_backend(
            backend, _KernelIdempotencyStore, clock)
        if self.backend == "rust":
            self._store: Any = _KernelIdempotencyStore(
                ttl, in_flight_ttl, max_entries, max_body_bytes)
        else:
            self._store = _PyIdempotencyStore(
                ttl, in_flight_ttl, max_entries, max_body_bytes,
                clock or time.monotonic)

    def begin(self, key: str, fingerprint: str) -> tuple[str, Any]:
        return self._store.begin(key, fingerprint)

    def complete(self, key: str, fingerprint: str, status: int,
                 headers: list[tuple[str, str]], body: bytes) -> bool:
        return bool(self._store.complete(
            key, fingerprint, status, headers, body))

    def abort(self, key: str, fingerprint: str) -> None:
        self._store.abort(key, fingerprint)

    def metrics(self) -> dict[str, int]:
        return dict(self._store.metrics())


_REPLAY_DROP_HEADERS = {"content-length", "connection", "set-cookie",
                        "transfer-encoding"}


class IdempotencyMiddleware:
    """``Idempotency-Key`` replay protection for mutating methods.

    First request with a key executes and its response (status <
    ``store_status_below``, non-streaming, body within bound) is
    stored for ``ttl`` seconds; a retry with the same key and the
    same fingerprint (method + path + query + content-type + body
    hash) replays it with ``Idempotency-Replayed: true`` instead of
    re-executing. Same key, different fingerprint: **422**. Same key
    while the first is still running: single-flight — wait up to
    ``wait_timeout`` for the stored response (``in_flight="wait"``,
    default) or **409** immediately (``in_flight="conflict"``);
    a wait that times out also 409s with ``Retry-After: 1``.

    Keys are scoped by ``scope`` (default: api-key / tenant / user /
    IP, first present) so one client cannot replay or probe another's
    keys. Handler exceptions and 5xx/streaming/oversize responses are
    not stored — the claim is released and a retry re-executes.
    ``required=True`` 400s mutating requests without a key.
    Per-worker unless ``store=`` is shared (module docstring)."""

    def __init__(self, ttl: float = 86_400.0, *,
                 header: str = "idempotency-key",
                 methods: Any = ("POST", "PUT", "PATCH", "DELETE"),
                 required: bool = False,
                 in_flight: str = "wait", wait_timeout: float = 5.0,
                 in_flight_ttl: float = 60.0,
                 max_entries: int = 10_000,
                 max_body_bytes: int = 1_048_576,
                 store_status_below: int = 500,
                 scope: Any = None,
                 backend: str = "auto",
                 clock: Callable[[], float] | None = None,
                 store: Any = None) -> None:
        if in_flight not in ("wait", "conflict"):
            raise ValueError("in_flight must be 'wait' or 'conflict'")
        self.header = header.lower()
        self.methods = frozenset(m.upper() for m in methods)
        self.required = required
        self.in_flight = in_flight
        self.wait_timeout = wait_timeout
        self.store_status_below = store_status_below
        self.scope = scope if scope is not None else [
            api_key_key(), tenant_key(), user_key()]
        self.store = store or IdempotencyStore(
            ttl, in_flight_ttl=in_flight_ttl, max_entries=max_entries,
            max_body_bytes=max_body_bytes, backend=backend, clock=clock)
        self._done: dict[str, asyncio.Event] = {}
        self._conflicts = 0

    @property
    def backend(self) -> str:
        return getattr(self.store, "backend", "shared")

    def metrics(self) -> dict[str, int]:
        return {**self.store.metrics(), "conflicts": self._conflicts}

    @staticmethod
    def _fingerprint(request: Request) -> str:
        digest = hashlib.sha256()
        for part in (request.method, request.path, request.raw_query,
                     request.headers.get("content-type") or ""):
            digest.update(part.encode())
            digest.update(b"\0")
        digest.update(request.body)
        return digest.hexdigest()

    def _replay(self, stored: tuple[int, list[tuple[str, str]], bytes],
                ) -> Response:
        status, headers, body = stored
        kept = [(k, v) for k, v in headers
                if k.lower() not in _REPLAY_DROP_HEADERS]
        response = Response(body, status=status, headers=dict(kept))
        response.headers = kept  # preserve duplicates/order exactly
        _set_header(response, "idempotency-replayed", "true")
        return response

    async def __call__(self, request: Request, next_call: Any) -> Response:
        if request.method not in self.methods:
            return await next_call()
        raw_key = request.headers.get(self.header)
        if not raw_key:
            if self.required:
                return _problem(
                    request, 400,
                    f"{self.header} header is required for "
                    f"{request.method}")
            return await next_call()
        if len(raw_key) > 255 or any(
                not 33 <= ord(ch) <= 126 for ch in raw_key):
            return _problem(request, 400, f"invalid {self.header} header")
        key = f"{_resolve_key(self.scope, request)}:{raw_key}"
        fingerprint = self._fingerprint(request)
        deadline = time.monotonic() + self.wait_timeout
        while True:
            outcome, stored = self.store.begin(key, fingerprint)
            if outcome == "leader":
                break
            if outcome == "replay":
                return self._replay(stored)
            if outcome == "mismatch":
                return _problem(
                    request, 422,
                    "idempotency key already used with a different "
                    "request")
            # in_flight
            remaining = deadline - time.monotonic()
            if self.in_flight == "conflict" or remaining <= 0:
                self._conflicts += 1
                return _problem(
                    request, 409,
                    "a request with this idempotency key is in flight",
                    headers={"retry-after": "1"})
            event = self._done.setdefault(key, asyncio.Event())
            try:
                await asyncio.wait_for(event.wait(),
                                       timeout=min(remaining, 0.25))
            except asyncio.TimeoutError:
                pass  # re-check store (leader may be another process)
        event = self._done.setdefault(key, asyncio.Event())
        try:
            response = await next_call()
        except BaseException:
            self.store.abort(key, fingerprint)
            event.set()
            self._done.pop(key, None)
            raise
        if (response._stream is None
                and response.status < self.store_status_below):
            stored_ok = self.store.complete(
                key, fingerprint, response.status,
                list(response.headers), response.body or b"")
        else:
            self.store.abort(key, fingerprint)
            stored_ok = False
        # Wake waiters only after the store reflects the outcome.
        event.set()
        self._done.pop(key, None)
        _set_header(response, "idempotency-replayed", "false")
        _set_header(response, "idempotency-stored",
                    "true" if stored_ok else "false")
        return response


# ---------------------------------------------------------------------------
# Cache decorator
# ---------------------------------------------------------------------------

class _PyLruCache:
    """Bounded LRU, per-entry TTL + SWR window; values are objects."""

    def __init__(self, max_entries: int, clock: Callable[[], float]) -> None:
        self.max_entries = max_entries
        self.clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[Any, float, float, float]] = \
            OrderedDict()  # key -> (value, stored_at, ttl, swr)
        self._counts = dict.fromkeys(
            ("hits", "stale_hits", "misses", "puts", "evicted",
             "expired"), 0)

    def get(self, key: str) -> tuple[str, Any, float, float]:
        now = self.clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._counts["misses"] += 1
                return "miss", None, 0.0, 0.0
            value, stored_at, ttl, swr = entry
            age = max(0.0, now - stored_at)
            if age < ttl:
                self._entries.move_to_end(key)
                self._counts["hits"] += 1
                return "fresh", value, age, ttl - age
            if age < ttl + swr:
                self._entries.move_to_end(key)
                self._counts["stale_hits"] += 1
                return "stale", value, age, 0.0
            del self._entries[key]
            self._counts["expired"] += 1
            self._counts["misses"] += 1
            return "miss", None, 0.0, 0.0

    def put(self, key: str, value: Any, ttl: float, swr: float) -> None:
        with self._lock:
            if key not in self._entries:
                while len(self._entries) >= self.max_entries:
                    self._entries.popitem(last=False)
                    self._counts["evicted"] += 1
            self._entries[key] = (value, self.clock(), ttl, swr)
            self._entries.move_to_end(key)
            self._counts["puts"] += 1

    def invalidate(self, key: str) -> bool:
        with self._lock:
            return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {**self._counts, "entries": len(self._entries)}


class _RustLruCache:
    """Rust LRU; values pickled (own-process data only — never feed
    untrusted bytes to this store)."""

    def __init__(self, max_entries: int) -> None:
        self._store = _KernelCache(max_entries)

    def get(self, key: str) -> tuple[str, Any, float, float]:
        state, raw, age, remaining = self._store.get(key)
        if raw is None:
            return state, None, age, remaining
        return state, pickle.loads(raw), age, remaining  # noqa: S301

    def put(self, key: str, value: Any, ttl: float, swr: float) -> None:
        self._store.put(key, pickle.dumps(value, protocol=4), ttl, swr)

    def invalidate(self, key: str) -> bool:
        return bool(self._store.invalidate(key))

    def clear(self) -> None:
        self._store.clear()

    def metrics(self) -> dict[str, int]:
        return dict(self._store.metrics())


def _is_request(value: Any) -> bool:
    return isinstance(value, Request)


def _copy_response(response: Response) -> Response:
    clone = Response(response.body or b"", status=response.status)
    clone.headers = list(response.headers)
    clone._set_cookies = list(response._set_cookies)
    return clone


def cache(ttl: float = 60.0, *, swr: float = 0.0,
          max_entries: int = 1024, vary: Any = (),
          key: Callable[..., Any] | None = None,
          statuses: Any = (200,),
          backend: str = "auto",
          clock: Callable[[], float] | None = None) -> Callable[..., Any]:
    """Cache a handler or plain function: bounded LRU, single-flight,
    optional stale-while-revalidate.

    Handler mode (first arg is a ``Request``): key is method + path +
    query + ``vary`` header values; only GET/HEAD and ``statuses``
    non-streaming responses are cached; hits get a **copy** with
    ``X-Cache: HIT|MISS|STALE``, ``Age`` and
    ``Cache-Control: private, max-age=<remaining>`` (private: this is
    a server-side cache, shared caches must not reuse per-user data —
    override the header in the handler if truly public). Note the
    key does not include auth/cookies unless you ``vary`` on them or
    pass ``key=`` — caching a per-user handler without that leaks
    across users.

    Function mode: key from args/kwargs (or ``key(*args, **kwargs)``);
    sync and async functions both work. Exceptions are never cached;
    concurrent callers share one execution (single-flight) and its
    result/exception. With ``swr>0``, a stale value inside the SWR
    window is served immediately while one background refresh runs;
    a failed refresh keeps serving stale until the window ends.

    Default backend is the Python object LRU even when Rust is
    present (no pickle on the hot path); ``backend="rust"`` stores
    pickled bytes in the Rust LRU. Per-worker either way.
    The wrapper exposes ``cache_info()``, ``cache_clear()`` and
    ``cache_backend``.
    """
    if ttl <= 0 or swr < 0 or max_entries < 1:
        raise ValueError("ttl > 0, swr >= 0, max_entries >= 1")
    vary_headers = tuple(str(v).lower() for v in (vary or ()))
    cache_statuses = frozenset(statuses)
    if backend == "auto":
        backend = "python"
    resolved = _pick_backend(backend, _KernelCache, clock)
    store: Any = (_RustLruCache(max_entries) if resolved == "rust"
                  else _PyLruCache(max_entries, clock or time.monotonic))
    flights_async: dict[str, asyncio.Task[Any]] = {}
    flights_sync: dict[str, threading.Event] = {}
    flights_lock = threading.Lock()
    extra = {"single_flight_waits": 0, "refreshes": 0,
             "refresh_errors": 0, "bypassed": 0}

    def request_of(args: tuple[Any, ...],
                   kwargs: dict[str, Any]) -> Request | None:
        # Handlers are called with request as a kwarg by dispatch,
        # positionally when user code calls them directly.
        if args and _is_request(args[0]):
            return args[0]
        for value in kwargs.values():
            if _is_request(value):
                return value
        return None

    def make_key(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str | None:
        if key is not None:
            return str(key(*args, **kwargs))
        request = request_of(args, kwargs)
        if request is not None:
            if request.method not in ("GET", "HEAD"):
                return None
            parts = [request.method, request.path, request.raw_query]
            parts += [f"{h}={request.headers.get(h) or ''}"
                      for h in vary_headers]
            # Extra handler args (path params etc.) join the key.
            parts += [repr(a) for a in args if not _is_request(a)]
            parts += [f"{k}={v!r}" for k, v in sorted(kwargs.items())
                      if not _is_request(v)]
            return "\0".join(parts)
        return repr((args, sorted(kwargs.items())))

    def normalize(args: tuple[Any, ...], kwargs: dict[str, Any],
                  value: Any) -> Any:
        # Handler mode: dict/list/str returns become Responses so
        # X-Cache/Age headers always have somewhere to live.
        if request_of(args, kwargs) is not None and not isinstance(
                value, Response):
            if isinstance(value, (dict, list)):
                return Response.json(value)
            if isinstance(value, str):
                return Response.text(value)
        return value

    def cacheable(value: Any) -> bool:
        if isinstance(value, Response):
            return (value._stream is None
                    and value.status in cache_statuses)
        return True

    def present(value: Any, state: str, age: float,
                remaining: float) -> Any:
        if isinstance(value, Response):
            response = _copy_response(value)
            _set_header(response, "x-cache", state)
            _set_header(response, "age", str(int(age)))
            if response.header("cache-control") is None:
                _set_header(response, "cache-control",
                            f"private, max-age={max(0, int(remaining))}")
            return response
        return value

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                cache_key = make_key(args, kwargs)
                if cache_key is None:
                    extra["bypassed"] += 1
                    return await fn(*args, **kwargs)
                state, value, age, remaining = store.get(cache_key)
                if state == "fresh":
                    return present(value, "HIT", age, remaining)
                if state == "stale":
                    _refresh_async(cache_key, args, kwargs)
                    return present(value, "STALE", age, 0.0)
                task = flights_async.get(cache_key)
                if task is None:
                    task = asyncio.ensure_future(
                        _execute_async(cache_key, args, kwargs))
                    flights_async[cache_key] = task
                else:
                    extra["single_flight_waits"] += 1
                # Shield: one waiter cancelling must not kill the
                # execution everyone else is waiting on.
                result = await asyncio.shield(task)
                return present(result, "MISS", 0.0, ttl)

            async def _execute_async(cache_key: str, args: Any,
                                     kwargs: Any) -> Any:
                try:
                    value = normalize(args, kwargs, await fn(*args, **kwargs))
                    if cacheable(value):
                        store.put(cache_key, value, ttl, swr)
                    return value
                finally:
                    flights_async.pop(cache_key, None)

            def _refresh_async(cache_key: str, args: Any,
                               kwargs: Any) -> None:
                if cache_key in flights_async:
                    return
                extra["refreshes"] += 1

                async def refresh() -> None:
                    try:
                        value = normalize(args, kwargs, await fn(*args, **kwargs))
                        if cacheable(value):
                            store.put(cache_key, value, ttl, swr)
                    except Exception:  # noqa: BLE001 - keep stale
                        extra["refresh_errors"] += 1
                    finally:
                        flights_async.pop(cache_key, None)

                flights_async[cache_key] = asyncio.ensure_future(refresh())

            wrapper: Any = async_wrapper
        else:
            @functools.wraps(fn)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                cache_key = make_key(args, kwargs)
                if cache_key is None:
                    extra["bypassed"] += 1
                    return fn(*args, **kwargs)
                while True:
                    state, value, age, remaining = store.get(cache_key)
                    if state == "fresh":
                        return present(value, "HIT", age, remaining)
                    if state == "stale":
                        _refresh_sync(cache_key, args, kwargs)
                        return present(value, "STALE", age, 0.0)
                    with flights_lock:
                        event = flights_sync.get(cache_key)
                        if event is None:
                            event = threading.Event()
                            flights_sync[cache_key] = event
                            leader = True
                        else:
                            leader = False
                    if leader:
                        break
                    extra["single_flight_waits"] += 1
                    event.wait()
                    # Leader finished: loop to read its result; if it
                    # raised (nothing cached) one waiter re-executes.
                try:
                    value = normalize(args, kwargs, fn(*args, **kwargs))
                    if cacheable(value):
                        store.put(cache_key, value, ttl, swr)
                    return present(value, "MISS", 0.0, ttl)
                finally:
                    with flights_lock:
                        flights_sync.pop(cache_key, None)
                    event.set()

            def _refresh_sync(cache_key: str, args: Any,
                              kwargs: Any) -> None:
                with flights_lock:
                    if cache_key in flights_sync:
                        return
                    event = threading.Event()
                    flights_sync[cache_key] = event
                extra["refreshes"] += 1

                def refresh() -> None:
                    try:
                        value = normalize(args, kwargs, fn(*args, **kwargs))
                        if cacheable(value):
                            store.put(cache_key, value, ttl, swr)
                    except Exception:  # noqa: BLE001 - keep stale
                        extra["refresh_errors"] += 1
                    finally:
                        with flights_lock:
                            flights_sync.pop(cache_key, None)
                        event.set()

                threading.Thread(target=refresh, daemon=True).start()

            wrapper = sync_wrapper

        wrapper.cache_info = lambda: {**store.metrics(), **extra}
        wrapper.cache_clear = store.clear
        wrapper.cache_backend = resolved
        return wrapper

    return decorate
