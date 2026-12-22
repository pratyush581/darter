"""Runtime services: retry with backoff+jitter, circuit breaker,
blocking work off the loop, background tasks, scheduled jobs, an upstream
HTTP pool with streaming passthrough, and tiered load shedding.
"""

from __future__ import annotations

import asyncio
import inspect
import random
import time
from typing import Any, Callable, Optional

from .errors import ServiceUnavailable

__all__ = [
    "retry",
    "CircuitBreaker",
    "run_blocking",
    "Scheduler",
    "Shedder",
    "Upstream",
]


async def retry(
    func: Callable[..., Any],
    *args: Any,
    retries: int = 3,
    backoff: float = 0.1,
    max_backoff: float = 10.0,
    jitter: bool = True,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    **kwargs: Any,
) -> Any:
    """Calls func with exponential backoff and jitter; re-raises after `retries`."""
    delay = backoff
    last_error: Optional[BaseException] = None
    for attempt in range(retries + 1):
        try:
            value = func(*args, **kwargs)
            if inspect.isawaitable(value):
                value = await value
            return value
        except exceptions as exc:  # noqa: PERF203
            last_error = exc
            if attempt == retries:
                break
            sleep = delay if not jitter else delay * (0.5 + random.random())
            await asyncio.sleep(min(sleep, max_backoff))
            delay = min(delay * 2, max_backoff)
    assert last_error is not None
    raise last_error


class CircuitBreaker:
    """Opens after `failure_threshold` consecutive failures; half-opens after
    `reset_timeout` seconds and lets one call through to probe."""

    def __init__(self, failure_threshold: int = 5, reset_timeout: float = 10.0) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._failures = 0
        self._opened_at: Optional[float] = None
        self.state = "closed"  # closed | open | half-open

    def _allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "half-open":
            return True
        if self._opened_at is not None and \
                time.monotonic() - self._opened_at >= self.reset_timeout:
            self.state = "half-open"
            return True
        return False

    async def call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if not self._allow():
            raise ServiceUnavailable("circuit breaker open")
        try:
            value = func(*args, **kwargs)
            if inspect.isawaitable(value):
                value = await value
        except Exception:
            self._failures += 1
            if self.state == "half-open" or self._failures >= self.failure_threshold:
                self.state = "open"
                self._opened_at = time.monotonic()
            raise
        self._failures = 0
        self.state = "closed"
        return value


async def run_blocking(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Runs blocking work on a worker thread, off the event loop."""
    loop = asyncio.get_running_loop()
    call = lambda: func(*args, **kwargs)  # noqa: E731
    return await loop.run_in_executor(None, call)


class Scheduler:
    """Periodic jobs: `scheduler.every(seconds, job)`; errors are logged and
    the job keeps its schedule."""

    def __init__(self, logger: Any) -> None:
        self._jobs: list[tuple[float, Callable[[], Any]]] = []
        self._tasks: list[asyncio.Task[Any]] = []
        self.logger = logger

    def every(self, seconds: float, job: Callable[[], Any]) -> None:
        self._jobs.append((seconds, job))

    def start(self) -> None:
        for seconds, job in self._jobs:
            self._tasks.append(asyncio.create_task(self._loop(seconds, job)))

    def start_on(self, loop: asyncio.AbstractEventLoop) -> None:
        """Starts the jobs on an external loop (the background thread's loop
        when the Rust engine owns the main loop)."""
        for seconds, job in self._jobs:
            loop.call_soon_threadsafe(self._start_job, seconds, job)

    def _start_job(self, seconds: float, job: Callable[[], Any]) -> None:
        self._tasks.append(asyncio.create_task(self._loop(seconds, job)))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _loop(self, seconds: float, job: Callable[[], Any]) -> None:
        while True:
            await asyncio.sleep(seconds)
            started = time.monotonic()
            try:
                value = job()
                if inspect.isawaitable(value):
                    await value
                self.logger.debug("scheduled_job", seconds=seconds,
                                  duration_ms=round((time.monotonic() - started) * 1000, 2))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error("scheduled_job_failed", seconds=seconds,
                                  error=f"{type(exc).__name__}: {exc}")


class Shedder:
    """Tiered load shedding, the same tiers as the Rust server.

    - tier 0 (full): busy below the soft limit; admitted immediately
    - tier 1 (degraded): busy between soft and hard; new connections wait in
      a short TTL queue for a slot, then shed with 503 if it expires
    - tier 2 (minimal): busy at the hard limit; immediate 503

    `level` is the current tier; handlers read `request.load_level` (set per
    request) or `app.load_level` (last observed) to degrade: full
    (ws+agent) -> SSE-only -> polling.
    """

    def __init__(self, soft_limit: int = 50_000, hard_limit: int = 100_000,
                 queue_ttl: float = 2.0) -> None:
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self.queue_ttl = queue_ttl
        self._busy = 0
        self.level = 0

    def _recompute(self) -> None:
        if self._busy >= self.hard_limit:
            self.level = 2
        elif self._busy >= self.soft_limit:
            self.level = 1
        else:
            self.level = 0

    def _try_admit(self) -> bool:
        if self._busy >= self.hard_limit:
            return False
        self._busy += 1
        self._recompute()
        return True

    async def admit(self) -> bool:
        if self._busy >= self.hard_limit:
            return False
        if self._busy < self.soft_limit:
            return self._try_admit()
        deadline = time.monotonic() + self.queue_ttl
        while True:
            if self._try_admit():
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.01)

    def release(self) -> None:
        self._busy = max(0, self._busy - 1)
        self._recompute()


class _UpstreamBodyReader:
    def __init__(self, reader: Optional[asyncio.StreamReader], remaining: Optional[int],
                 chunked: bool, pair: Optional[tuple[Any, Any]], pool: "Upstream",
                 *, prefix: bytes = b"") -> None:
        self._reader = reader
        self._remaining = remaining
        self._chunked = chunked
        self._chunk_left = 0
        self._done = False
        self._pair = pair
        self._pool = pool
        self._prefix = prefix
        self._released = False

    async def read(self, size: int = 65536) -> bytes:
        if size <= 0:
            return b""
        if self._prefix:
            chunk = self._prefix[:size]
            self._prefix = self._prefix[size:]
            if not self._prefix and self._reader is None:
                self._done = True
            return chunk
        if self._done:
            return b""
        if self._reader is None:
            self._done = True
            return b""
        chunk = await (self._read_chunked(size) if self._chunked else self._read_sized(size))
        if not chunk:
            self._done = True
        return chunk

    async def _read_sized(self, size: int) -> bytes:
        assert self._reader is not None
        if self._remaining is None or self._remaining <= 0:
            return b""
        want = min(size, self._remaining)
        data = await self._reader.readexactly(want)
        self._remaining -= want
        return data

    async def _read_chunked(self, size: int) -> bytes:
        assert self._reader is not None
        if self._chunk_left == 0:
            line = await self._reader.readline()
            if not line or line in (b"\r\n", b"\n"):
                return b""
            length = int(line.strip().split(b";")[0], 16)
            if length == 0:
                await self._reader.readline()  # trailing CRLF
                return b""
            self._chunk_left = length
        want = min(size, self._chunk_left)
        data = await self._reader.readexactly(want)
        self._chunk_left -= want
        if self._chunk_left == 0:
            await self._reader.readexactly(2)
        return data

    async def close(self) -> None:
        """Discard the rest of the body and return the connection to the pool."""
        while not self._done:
            if not await self.read(65536):
                break
        if self._pair is not None and not self._released:
            self._released = True
            self._pool._release(self._pair)


class Upstream:
    """Pooled HTTP/1.1 client for upstream calls (LLM APIs and friends):
    keep-alive connection pool, streaming passthrough, retry + breaker."""

    def __init__(self, base_url: str, *, pool_size: int = 16,
                 connect_timeout: float = 10.0, breaker: Optional[CircuitBreaker] = None,
                 retry_options: Optional[dict[str, Any]] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.pool_size = pool_size
        self.connect_timeout = connect_timeout
        self.breaker = breaker or CircuitBreaker()
        self.retry_options = retry_options or {"retries": 2, "backoff": 0.2}
        self._pool: asyncio.Queue[Any] = asyncio.Queue(maxsize=pool_size)
        self._host = ""
        self._port = 80
        self._tls = False

    def _parse_base(self) -> None:
        target = self.base_url
        tls = target.startswith("https://")
        rest = target.split("://", 1)[1]
        host, _, rest = rest.partition("/")
        port = 443 if tls else 80
        if ":" in host:
            host, _, port_text = host.partition(":")
            port = int(port_text)
        self._host, self._port, self._tls = host, port, tls

    async def _connect(self) -> Any:
        if not self._host:
            self._parse_base()
        open_conn = asyncio.open_connection(
            self._host, self._port, ssl=self._tls or None,
        )
        reader, writer = await asyncio.wait_for(open_conn, self.connect_timeout)
        return reader, writer

    async def request(
        self, method: str, path: str, *,
        body: Optional[bytes] = None, headers: Optional[dict[str, str]] = None,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, str], Optional[_UpstreamBodyReader], bytes]:
        """Returns (status, headers, body_reader_or_None, buffered_body).

        With stream=True use request_stream() instead.
        """
        status, resp_headers, reader, buffered = await retry(
            self._request_once, method, path, body, headers or {},
            **self.retry_options,
        )
        return status, resp_headers, reader, buffered

    async def request_stream(
        self, method: str, path: str, *,
        body: Optional[bytes] = None, headers: Optional[dict[str, str]] = None,
    ) -> tuple[int, dict[str, str], _UpstreamBodyReader]:
        """Streaming passthrough: the reader yields upstream chunks as they
        arrive, so LLM tokens flow end to end without full buffering."""
        status, resp_headers, reader, buffered = await retry(
            self._request_once, method, path, body, headers or {},
            **self.retry_options,
        )
        if reader is None:
            reader = _UpstreamBodyReader(None, 0, False, None, self, prefix=buffered)
        elif buffered:
            reader._prefix = buffered
        return status, resp_headers, reader

    async def _request_once(
        self, method: str, path: str, body: Optional[bytes],
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], Optional[_UpstreamBodyReader], bytes]:
        if not self._host:
            self._parse_base()

        async def attempt() -> tuple[int, dict[str, str], Optional[_UpstreamBodyReader], bytes]:
            pair: Optional[tuple[Any, Any]] = None
            try:
                if not self._pool.empty():
                    pair = self._pool.get_nowait()
                else:
                    pair = await self._connect()
                reader, writer = pair
                payload = body or b""
                out = [
                    f"{method} {path} HTTP/1.1\r\n",
                    f"host: {self._host}\r\n",
                    "connection: keep-alive\r\n",
                ]
                if payload and "content-length" not in {k.lower() for k in headers}:
                    out.append(f"content-length: {len(payload)}\r\n")
                for key, value in headers.items():
                    out.append(f"{key}: {value}\r\n")
                out.append("\r\n")
                writer.write("".join(out).encode("latin-1"))
                if payload:
                    writer.write(payload)
                await writer.drain()

                status_line = await reader.readline()
                parts = status_line.strip().split(b" ")
                status = int(parts[1])
                resp_headers: dict[str, str] = {}
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = line.strip().decode("latin-1").partition(":")
                    resp_headers[name.strip().lower()] = value.strip()
                remaining: Optional[int] = None
                chunked = "chunked" in resp_headers.get("transfer-encoding", "")
                if "content-length" in resp_headers:
                    remaining = int(resp_headers["content-length"])
                buffered = b""
                if remaining == 0 and not chunked:
                    self._release(pair)
                elif remaining is None and not chunked:
                    self._release(pair)
                elif remaining is not None and remaining <= 256 * 1024 and not chunked:
                    buffered = await reader.readexactly(remaining)
                    self._release(pair)
                else:
                    return (status, resp_headers,
                            _UpstreamBodyReader(reader, remaining, chunked, pair, self),
                            buffered)
                return status, resp_headers, None, buffered
            except Exception:
                if pair is not None:
                    try:
                        pair[1].close()
                    except Exception:  # noqa: S110
                        pass
                raise

        return await self.breaker.call(attempt)

    def _release(self, pair: tuple[Any, Any]) -> None:
        if self._pool.qsize() < self._pool.maxsize:
            self._pool.put_nowait(pair)
        else:
            try:
                pair[1].close()
            except Exception:  # noqa: S110
                pass
