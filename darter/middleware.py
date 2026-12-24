"""Built-in middleware: request-id, gzip, rate limiting.

Register with the app helpers (recommended — they wrap the whole
dispatch, so error responses are covered too)::

    app.add_request_id()                  # first: outermost
    app.add_gzip()
    app.add_rate_limit(limit=100, window=60)

or ``app.add_middleware(RequestIdMiddleware())``. Registration order
is outermost-first. The instances are also plain
``mw(request, next_call)`` callables usable with ``@app.middleware``,
but that inner chain only wraps the handler, so error responses
produced outside it (validation, auth, handler exceptions mapped by
the framework) would miss the headers/compression — prefer the
helpers.

Scope, honestly: middleware applies to dispatched HTTP routes
including their error responses. It does not apply to websockets,
the prebuilt static fast path (``static_route``/``health_route``),
or router-generated 404/405 responses — same boundary as CORS.
"""

from __future__ import annotations

import asyncio
import gzip as gzip_module
import math
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from .errors import problem_body
from .http import Request, Response

__all__ = ["GZipMiddleware", "RateLimitMiddleware", "RequestIdMiddleware"]


def _set_header(response: Response, name: str, value: str) -> None:
    response.headers = [(k, v) for k, v in response.headers
                        if k.lower() != name.lower()]
    response.headers.append((name, value))


def _add_vary(response: Response, value: str) -> None:
    existing = [v for k, v in response.headers if k.lower() == "vary"]
    values = [part.strip() for header in existing
              for part in header.split(",") if part.strip()]
    if "*" in values or value.lower() in {v.lower() for v in values}:
        return
    _set_header(response, "vary", ", ".join([*values, value]))


class RequestIdMiddleware:
    """Honor or generate ``X-Request-ID``; bind it to the log context.

    A valid incoming id (printable ASCII, <=128 chars, no spaces) is
    echoed back and used as the structured-log ``request_id`` for the
    whole request flow; anything else is replaced with a generated
    id. The id is also ``request.state["request_id"]``.
    ``trust_incoming=False`` always generates (use when clients must
    not choose their own ids)."""

    def __init__(self, header: str = "x-request-id", *,
                 trust_incoming: bool = True,
                 generator: Callable[[], str] | None = None) -> None:
        self.header = header.lower()
        self.trust_incoming = trust_incoming
        self.generator = generator or (lambda: uuid.uuid4().hex)

    def _valid(self, value: str | None) -> bool:
        return value is not None and 0 < len(value) <= 128 and all(
            33 <= ord(ch) <= 126 for ch in value)

    async def __call__(self, request: Request, next_call: Any) -> Response:
        incoming = request.headers.get(self.header)
        if self.trust_incoming and self._valid(incoming):
            request_id = str(incoming)
        else:
            request_id = self.generator()
        request.state["request_id"] = request_id
        from .logs import current_context, set_context

        context = current_context()
        context["request_id"] = request_id
        set_context(context)
        response = await next_call()
        _set_header(response, self.header, request_id)
        return response


_DEFAULT_GZIP_TYPES = (
    "text/",
    "application/json",
    "application/problem+json",
    "application/javascript",
    "application/xml",
    "application/xhtml+xml",
    "image/svg+xml",
)


class GZipMiddleware:
    """Compress responses with gzip when the client accepts it.

    Only allowlisted content types (text/*, JSON, JS, XML, SVG by
    default; SSE ``text/event-stream`` is never compressed), only
    bodies of at least ``minimum_size`` bytes (streams are buffered
    up to the threshold before deciding), never 1xx/204/304/206
    (range) or already-encoded responses. Sets ``Content-Encoding:
    gzip`` and ``Vary: Accept-Encoding`` (Vary is set for compressible
    responses even when this client did not accept gzip, so shared
    caches key correctly)."""

    def __init__(self, minimum_size: int = 500, *,
                 compresslevel: int = 6,
                 content_types: Any = None) -> None:
        if minimum_size < 0:
            raise ValueError("minimum_size must be >= 0")
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.content_types = tuple(content_types or _DEFAULT_GZIP_TYPES)

    def _compressible(self, response: Response) -> bool:
        if response.status < 200 or response.status in (204, 304, 206):
            return False
        if response.header("content-encoding"):
            return False
        content_type = (response.header("content-type") or "") \
            .split(";")[0].strip().lower()
        if content_type == "text/event-stream":
            return False
        return any(content_type.startswith(prefix)
                   for prefix in self.content_types)

    @staticmethod
    def _accepts_gzip(request: Request) -> bool:
        header = request.headers.get("accept-encoding") or ""
        accepted: dict[str, float] = {}
        for part in header.split(","):
            name, _, params = part.strip().partition(";")
            quality = 1.0
            for param in params.split(";"):
                param = param.strip()
                if param.startswith("q="):
                    try:
                        quality = float(param[2:])
                    except ValueError:
                        quality = 0.0
            if name.strip():
                accepted[name.strip().lower()] = quality
        if "gzip" in accepted:
            return accepted["gzip"] > 0
        return accepted.get("*", 0.0) > 0

    async def __call__(self, request: Request, next_call: Any) -> Response:
        response = await next_call()
        if request.method == "HEAD" or not self._compressible(response):
            return response
        _add_vary(response, "Accept-Encoding")
        if not self._accepts_gzip(request):
            return response
        if response._stream is not None:
            # Headers go out before the stream is iterated, so buffer
            # up to the threshold now to decide compression honestly.
            # (SSE is excluded above; a slow trickle stream delays its
            # first bytes until minimum_size or exhaustion.)
            buffered, iterator, total = await self._buffer_stream(
                response._stream)
            if total < self.minimum_size:
                response._stream = self._replay(buffered, iterator)
            else:
                response.headers = [(k, v) for k, v in response.headers
                                    if k.lower() != "content-length"]
                _set_header(response, "content-encoding", "gzip")
                response._stream = self._gzip_chunks(buffered, iterator)
            response.stream = response._stream  # type: ignore[method-assign]
            return response
        body = response.body or b""
        if len(body) < self.minimum_size:
            return response
        if len(body) > 65536:
            compressed = await asyncio.to_thread(
                gzip_module.compress, body, self.compresslevel)
        else:
            compressed = gzip_module.compress(body, self.compresslevel)
        response.body = compressed
        response.headers = [(k, v) for k, v in response.headers
                            if k.lower() != "content-length"]
        _set_header(response, "content-encoding", "gzip")
        return response

    async def _buffer_stream(self, source: Any) -> Any:
        buffered: list[bytes] = []
        total = 0
        iterator = source.__aiter__()
        async for chunk in iterator:
            buffered.append(chunk)
            total += len(chunk)
            if total >= self.minimum_size:
                break
        return buffered, iterator, total

    @staticmethod
    async def _replay(buffered: list[bytes], iterator: Any) -> Any:
        for chunk in buffered:
            yield chunk
        async for chunk in iterator:
            yield chunk

    async def _gzip_chunks(self, buffered: list[bytes],
                           iterator: Any) -> Any:
        import zlib

        compressor = zlib.compressobj(
            self.compresslevel, zlib.DEFLATED, 31)  # gzip wrapper
        for chunk in buffered:
            data = compressor.compress(chunk)
            if data:
                yield data
        async for chunk in iterator:
            data = compressor.compress(chunk)
            if data:
                yield data
        tail = compressor.flush()
        if tail:
            yield tail


class RateLimitMiddleware:
    """In-memory token-bucket rate limiting, per worker process.

    ``limit`` requests per ``window`` seconds per key, refilled
    continuously; ``burst`` is the bucket capacity (default ``limit``).
    The key defaults to the client IP (``request.client_ip`` when
    proxy headers are trusted, else the socket peer); pass ``key`` as
    a header name (e.g. ``"x-api-key"``, falling back to IP) or a
    callable ``request -> str``. Over-limit requests get a 429
    problem-details body with ``Retry-After`` and ``X-RateLimit-*``
    headers (also set on allowed responses).

    Honest limits: buckets live in this process — with ``workers=N``
    the effective limit is N x ``limit`` (kernel-balanced, unevenly),
    and across hosts it multiplies again. For a hard global limit use
    a shared store / the load balancer / API gateway. Health and
    readiness paths are excluded by default so ALB health checks are
    never throttled (``exclude_paths=()`` to disable)."""

    def __init__(self, limit: int, window: float = 60.0, *,
                 burst: int | None = None,
                 key: Any = None,
                 trust_forwarded_for: bool = False,
                 max_keys: int = 10_000,
                 exclude_paths: Any = ("/healthz", "/readyz")) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if window <= 0:
            raise ValueError("window must be > 0")
        if burst is not None and burst < 1:
            raise ValueError("burst must be >= 1")
        self.limit = limit
        self.window = float(window)
        self.capacity = float(burst if burst is not None else limit)
        self.rate = limit / float(window)
        self.key = key
        self.trust_forwarded_for = trust_forwarded_for
        self.max_keys = max_keys
        self.exclude_paths = tuple(exclude_paths or ())
        self._buckets: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _key_for(self, request: Request) -> str:
        if callable(self.key):
            return str(self.key(request))
        if isinstance(self.key, str):
            value = request.headers.get(self.key)
            if value:
                return f"{self.key}:{value}"
        if self.trust_forwarded_for:
            forwarded = request.headers.get("x-forwarded-for")
            if forwarded:
                # Last entry is the one our trusted proxy appended.
                return forwarded.split(",")[-1].strip()
        client_ip = getattr(request, "client_ip", None)
        if client_ip:
            return str(client_ip)
        if request.client_addr:
            return str(request.client_addr[0])
        return "unknown"

    def _take(self, key: str) -> tuple[bool, int, int]:
        """(allowed, remaining, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_keys:
                    self._prune(now)
                bucket = [self.capacity, now]
                self._buckets[key] = bucket
            tokens = min(self.capacity,
                         bucket[0] + (now - bucket[1]) * self.rate)
            bucket[1] = now
            if tokens >= 1.0:
                bucket[0] = tokens - 1.0
                return True, int(bucket[0]), 0
            bucket[0] = tokens
            retry_after = max(1, math.ceil((1.0 - tokens) / self.rate))
            return False, 0, retry_after

    def _prune(self, now: float) -> None:
        # Drop full/idle buckets first, then oldest-seen, to bound memory
        # under key churn (spoofed IPs / API keys).
        idle = [key for key, (tokens, seen) in self._buckets.items()
                if now - seen > self.window
                and tokens + (now - seen) * self.rate >= self.capacity]
        for key in idle:
            del self._buckets[key]
        while len(self._buckets) >= self.max_keys and self._buckets:
            oldest = min(self._buckets, key=lambda k: self._buckets[k][1])
            del self._buckets[oldest]

    async def __call__(self, request: Request, next_call: Any) -> Response:
        if any(request.path == path or request.path.endswith(path)
               for path in self.exclude_paths):
            return await next_call()
        allowed, remaining, retry_after = self._take(self._key_for(request))
        reset = int(time.time() + max(
            0.0, (self.capacity - remaining) / self.rate))
        headers = {
            "x-ratelimit-limit": str(self.limit),
            "x-ratelimit-remaining": str(remaining),
            "x-ratelimit-reset": str(reset),
        }
        if not allowed:
            headers["retry-after"] = str(retry_after)
            problem = getattr(request.app, "problem_details", True)
            if problem:
                return Response.json(
                    problem_body(
                        429, detail="rate limit exceeded",
                        instance=request.path,
                        extensions={"retry_after": retry_after}),
                    status=429, headers=headers,
                    content_type="application/problem+json")
            return Response.json({"error": "rate limit exceeded"},
                                 status=429, headers=headers)
        response = await next_call()
        for name, value in headers.items():
            _set_header(response, name, value)
        return response
