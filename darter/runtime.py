"""Runtime services: retry with backoff+jitter, circuit breaker,
blocking work off the loop, background tasks, scheduled jobs, an upstream
HTTP pool with streaming passthrough, and tiered load shedding.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import random
import time
from collections.abc import Callable
from typing import Any

from .errors import ServiceUnavailable

__all__ = [
    "CircuitBreaker",
    "Scheduler",
    "Shedder",
    "Upstream",
    "retry",
    "run_blocking",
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
    last_error: BaseException | None = None
    for attempt in range(retries + 1):
        try:
            value = func(*args, **kwargs)
            if inspect.isawaitable(value):
                value = await value
            return value
        except exceptions as exc:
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
        self._opened_at: float | None = None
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
        except Exception:  # any failure counts toward opening the breaker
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
    return await loop.run_in_executor(None, functools.partial(func, *args, **kwargs))


class Scheduler:
    """Periodic jobs: `scheduler.every(seconds, job)`; errors are logged and
    the job keeps its schedule."""

    def __init__(self, logger: Any) -> None:
        self._jobs: list[tuple[float, Callable[[], Any]]] = []
        self._tasks: list[asyncio.Task[Any]] = []
        self.logger = logger

    def every(self, seconds: float, job: Callable[[], Any]) -> None:
        self._jobs.append((seconds, job))
        if any(not task.done() for task in self._tasks):
            # Registered after start(): begin running it now if we can.
            with contextlib.suppress(RuntimeError):
                loop = asyncio.get_running_loop()
                self._tasks.append(loop.create_task(self._loop(seconds, job)))

    def start(self) -> None:
        if any(not task.done() for task in self._tasks):
            return  # already running; serve() may be called again in tests
        self._tasks = [asyncio.create_task(self._loop(seconds, job))
                       for seconds, job in self._jobs]

    def start_on(self, loop: asyncio.AbstractEventLoop) -> None:
        """Starts the jobs on an external loop (the background thread's loop
        when the Rust engine owns the main loop)."""
        if any(not task.done() for task in self._tasks):
            return
        self._tasks = [loop.create_task(self._loop(seconds, job))
                       for seconds, job in self._jobs]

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
            except Exception as exc:  # noqa: BLE001 - a job must not kill its loop
                self.logger.error("scheduled_job_failed", seconds=seconds,
                                  error=f"{type(exc).__name__}: {exc}")


class Shedder:
    """Tiered load shedding (Python engine; the Rust core implements the
    same tiers in Admission): admit below soft_limit, degraded/queueing
    tier from soft_limit to hard_limit, shed (503) at hard_limit.
    Handlers read `app.shedder.level` to degrade further (full ->
    SSE-only -> polling)."""

    def __init__(self, soft_limit: int = 50_000, hard_limit: int = 100_000) -> None:
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self._busy = 0

    @property
    def level(self) -> int:
        """0 full, 1 degraded (queueing tier), 2 minimal (shedding)."""
        if self._busy >= self.hard_limit:
            return 2
        if self._busy >= self.soft_limit:
            return 1
        return 0

    @property
    def busy(self) -> int:
        return self._busy

    def admit(self) -> bool:
        if self._busy >= self.hard_limit:
            return False
        self._busy += 1
        return True

    def release(self) -> None:
        self._busy = max(0, self._busy - 1)


class _UpstreamBodyReader:
    """Streaming response body. read() yields chunks, b"" at end;
    close() drains any remainder and returns the connection to the pool
    (or closes it when the response was not keep-alive reusable)."""

    def __init__(self, reader: asyncio.StreamReader | None, remaining: int | None,
                 chunked: bool, pair: tuple[Any, Any] | None,
                 pool: Upstream | None, *, prefix: bytes = b"",
                 reusable: bool = True) -> None:
        self._reader = reader
        self._remaining = remaining
        self._chunked = chunked
        self._chunk_left = 0
        self._done = False
        self._closed = False
        self._pair = pair
        self._pool = pool
        self._prefix = prefix
        self._reusable = reusable and pair is not None and pool is not None

    async def read(self, size: int = 65536) -> bytes:
        if size <= 0:
            return b""
        if self._prefix:
            chunk, self._prefix = self._prefix[:size], self._prefix[size:]
            return chunk
        if self._done or self._reader is None:
            self._done = True
            return b""
        chunk = await (self._read_chunked(size) if self._chunked
                       else self._read_sized(size))
        if not chunk:
            self._done = True
        return chunk

    async def _read_sized(self, size: int) -> bytes:
        assert self._reader is not None
        if self._remaining is None:
            # Close-delimited body (no length, not chunked): read to EOF.
            return await self._reader.read(size)
        if self._remaining <= 0:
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
                while True:  # trailers, ended by a blank line
                    trailer = await self._reader.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                return b""
            self._chunk_left = length
        want = min(size, self._chunk_left)
        data = await self._reader.readexactly(want)
        self._chunk_left -= want
        if self._chunk_left == 0:
            await self._reader.readexactly(2)  # chunk-terminating CRLF
        return data

    async def close(self) -> None:
        """Discard the rest of the body and return the connection to the pool."""
        if self._closed:
            return
        self._closed = True
        try:
            while not self._done:
                if not await self.read(65536):
                    break
        except BaseException:
            self.abort()  # a half-drained connection must not be reused
            raise
        if self._reusable and self._pool is not None and self._pair is not None:
            self._pool._release(self._pair)
        elif self._pair is not None:
            with contextlib.suppress(Exception):
                self._pair[1].close()

    def abort(self) -> None:
        """Close the connection without draining; it is not pooled."""
        self._done = True
        self._closed = True
        if self._pair is not None:
            with contextlib.suppress(Exception):
                self._pair[1].close()


class Upstream:
    """Pooled HTTP/1.1 client for upstream calls (LLM APIs and friends):
    keep-alive connection pool, streaming passthrough, retry + breaker."""

    def __init__(self, base_url: str, *, pool_size: int = 16,
                 connect_timeout: float = 10.0, breaker: CircuitBreaker | None = None,
                 retry_options: dict[str, Any] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.pool_size = pool_size
        self.connect_timeout = connect_timeout
        self.breaker = breaker or CircuitBreaker()
        self.retry_options = retry_options or {"retries": 2, "backoff": 0.2}
        self._pool: asyncio.Queue[Any] = asyncio.Queue(maxsize=pool_size)
        self._host = ""
        self._port = 80
        self._tls = False
        self._prefix = ""

    def _parse_base(self) -> None:
        target = self.base_url
        if target.startswith("https://"):
            tls, rest = True, target[len("https://"):]
        elif target.startswith("http://"):
            tls, rest = False, target[len("http://"):]
        else:
            raise ValueError(f"Upstream base_url must start with http(s)://: {target!r}")
        host, _, prefix = rest.partition("/")
        port = 443 if tls else 80
        if host.startswith("["):  # IPv6 literal, optionally [::1]:8080
            closing = host.find("]")
            if closing < 0:
                raise ValueError(f"invalid Upstream base_url: {target!r}")
            if host[closing + 1:closing + 2] == ":":
                port = int(host[closing + 2:])
            host = host[1:closing]
        elif ":" in host:
            host, _, port_text = host.partition(":")
            port = int(port_text)
        if not host:
            raise ValueError(f"invalid Upstream base_url: {target!r}")
        self._host, self._port, self._tls = host, port, tls
        # A path in base_url acts as a prefix for every request path.
        self._prefix = f"/{prefix}" if prefix else ""

    async def _connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not self._host:
            self._parse_base()
        open_conn = asyncio.open_connection(
            self._host, self._port, ssl=self._tls or None,
        )
        reader, writer = await asyncio.wait_for(open_conn, self.connect_timeout)
        return reader, writer

    async def request(
        self, method: str, path: str, *,
        body: bytes | None = None, headers: dict[str, str] | None = None,
        timeout: float = 120.0,
    ) -> tuple[int, dict[str, str], bytes]:
        """Buffered request: returns (status, headers, body_bytes).

        The body is read in full (however large or chunked) and the
        connection returned to the pool before this returns. Use
        request_stream() to consume the body incrementally instead.
        ``timeout`` bounds the whole call, retries included.
        """
        reader: _UpstreamBodyReader | None = None

        async def run() -> tuple[int, dict[str, str], bytes]:
            nonlocal reader
            status, resp_headers, reader, buffered = await retry(
                self._request_once, method, path, body, headers or {},
                **self.retry_options,
            )
            if reader is None:
                return status, resp_headers, buffered
            chunks = [buffered] if buffered else []
            while True:
                chunk = await reader.read()
                if not chunk:
                    break
                chunks.append(chunk)
            await reader.close()
            return status, resp_headers, b"".join(chunks)

        try:
            return await asyncio.wait_for(run(), timeout)
        except BaseException:
            if reader is not None:
                reader.abort()
            raise

    async def request_stream(
        self, method: str, path: str, *,
        body: bytes | None = None, headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], _UpstreamBodyReader]:
        """Streaming passthrough: returns (status, headers, reader); the
        reader yields upstream chunks as they arrive, so LLM tokens flow
        end to end without full buffering. Call ``await reader.close()``
        when done (reading to b"" then closing returns the connection to
        the pool)."""
        status, resp_headers, reader, buffered = await retry(
            self._request_once, method, path, body, headers or {},
            **self.retry_options,
        )
        if reader is None:
            # Small/empty body was already buffered; present it as a stream.
            reader = _UpstreamBodyReader(None, 0, False, None, None,
                                         prefix=buffered)
        elif buffered:
            reader._prefix = buffered + reader._prefix
        return status, resp_headers, reader

    async def _request_once(
        self, method: str, path: str, body: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], _UpstreamBodyReader | None, bytes]:
        """One attempt. Internal 4-tuple: exactly one of reader/buffered
        carries the body (reader for large/chunked/close-delimited)."""
        if not self._host:
            self._parse_base()

        async def attempt() -> tuple[int, dict[str, str],
                                     _UpstreamBodyReader | None, bytes]:
            pair: tuple[Any, Any] | None = None
            try:
                pair = (self._pool.get_nowait() if not self._pool.empty()
                        else await self._connect())
                reader, writer = pair
                payload = body or b""
                full_path = self._prefix + path if self._prefix else path
                host_header = self._host
                if self._port != (443 if self._tls else 80):
                    host_header = f"{host_header}:{self._port}"
                out = [
                    f"{method} {full_path} HTTP/1.1\r\n",
                    f"host: {host_header}\r\n",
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
                if len(parts) < 2 or not parts[1].isdigit():
                    raise ConnectionError(
                        f"bad upstream status line: {status_line!r}")
                status = int(parts[1])
                resp_headers: dict[str, str] = {}
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = line.strip().decode("latin-1").partition(":")
                    resp_headers[name.strip().lower()] = value.strip()
                chunked = "chunked" in resp_headers.get("transfer-encoding", "")
                remaining: int | None = None
                if "content-length" in resp_headers:
                    remaining = int(resp_headers["content-length"])
                reusable = "close" not in resp_headers.get("connection", "").lower()
                no_body = (method.upper() == "HEAD" or status in (204, 304)
                           or 100 <= status < 200)
                if no_body or (remaining == 0 and not chunked):
                    if reusable:
                        self._release(pair)
                    else:
                        writer.close()
                    return status, resp_headers, None, b""
                if remaining is not None and remaining <= 256 * 1024 and not chunked:
                    buffered = await reader.readexactly(remaining)
                    if reusable:
                        self._release(pair)
                    else:
                        writer.close()
                    return status, resp_headers, None, buffered
                # Large, chunked, or close-delimited body: stream it.
                return (status, resp_headers,
                        _UpstreamBodyReader(reader, remaining, chunked, pair,
                                            self, reusable=reusable),
                        b"")
            except BaseException:
                # Any failure mid-request poisons the connection.
                if pair is not None:
                    with contextlib.suppress(Exception):
                        pair[1].close()
                raise

        return await self.breaker.call(attempt)

    def _release(self, pair: tuple[Any, Any]) -> None:
        writer = pair[1]
        if writer.is_closing() or self._pool.qsize() >= self._pool.maxsize:
            with contextlib.suppress(Exception):
                writer.close()
            return
        self._pool.put_nowait(pair)
