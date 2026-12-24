"""HTTP/1.1 server, Request and Response.

Single asyncio event loop, no thread-per-connection: reads are event-driven,
per-connection state is a few small buffers, writes are drained (so senders
get real backpressure). Streaming request bodies (uploads) and streaming
response bodies (SSE, file downloads, proxied LLM tokens) are first-class.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from email.utils import formatdate
from typing import Any, overload

from ._json import dumps as _json_dumps
from ._json import loads as _json_loads

__all__ = ["HTTPServer", "Headers", "Request", "Response"]

MAX_LINE = 16 * 1024
MAX_HEADERS = 128
DEFAULT_MAX_BODY = 1 * 1024 * 1024  # buffered request bodies

REASONS = {
    100: "Continue", 101: "Switching Protocols", 200: "OK", 201: "Created",
    202: "Accepted", 204: "No Content", 206: "Partial Content", 301: "Moved Permanently",
    302: "Found", 303: "See Other", 304: "Not Modified", 307: "Temporary Redirect",
    308: "Permanent Redirect", 400: "Bad Request", 401: "Unauthorized",
    403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 406: "Not Acceptable",
    408: "Request Timeout", 409: "Conflict", 410: "Gone", 413: "Payload Too Large",
    415: "Unsupported Media Type", 416: "Range Not Satisfiable",
    422: "Unprocessable Entity", 429: "Too Many Requests", 499: "Client Closed Request",
    500: "Internal Server Error", 501: "Not Implemented", 502: "Bad Gateway",
    503: "Service Unavailable", 504: "Gateway Timeout",
}


class Headers:
    """Case-insensitive, multi-value header mapping."""

    __slots__ = ("_d",)

    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None:
        self._d: dict[str, list[str]] = {}
        for key, value in items:
            self.add(key, value)

    def add(self, key: str, value: str) -> None:
        self._d.setdefault(key.lower(), []).append(value)

    @overload
    def get(self, key: str, default: str) -> str: ...
    @overload
    def get(self, key: str, default: str | None = None) -> str | None: ...
    def get(self, key: str, default: str | None = None) -> str | None:
        values = self._d.get(key.lower())
        return values[0] if values else default

    def get_all(self, key: str) -> list[str]:
        return list(self._d.get(key.lower(), ()))

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._d

    def items(self) -> Iterator[tuple[str, str]]:
        for key, values in self._d.items():
            for value in values:
                yield key, value

    def __iter__(self) -> Iterator[str]:
        return iter(self._d.keys())

    def __len__(self) -> int:
        return sum(len(v) for v in self._d.values())

    def __repr__(self) -> str:  # pragma: no cover
        return f"Headers({dict(self.items())!r})"


def parse_cookies(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        if "=" in part:
            name, _, value = part.partition("=")
            cookies[name.strip()] = urllib.parse.unquote(value.strip())
    return cookies


class Request:
    """One HTTP request. Route params land in `path_params`.

    Headers, cookies, query and body are lazy: they are parsed /
    materialized on first access and cached. On the Rust engine this
    means a handler that only reads path params never pays to build a
    Headers object, parse cookies/query, or copy the body out of Rust.
    """

    __slots__ = (
        "_body",
        "_body_reader",
        "_body_source",
        "_cookies",
        "_headers",
        "_multipart_source",
        "_path_params",
        "_query",
        "_raw_headers",
        "_raw_headers_source",
        "app",
        "client_addr",
        "method",
        "path",
        "raw_query",
        "route_id",
        "route_kwargs",
        "state",
        "start_time",
        "version",
    )

    def __init__(self, method: str, target: str, version: str, headers: Headers,
                 *, body: bytes = b"", body_reader: _BodyReader | None = None,
                 client_addr: tuple[str, int] | None = None) -> None:
        self.method = method.upper()
        self.version = version
        self._headers: Headers | None = headers
        self._raw_headers: list[tuple[str, str]] | None = None
        self._raw_headers_source: Any = None
        self.client_addr = client_addr
        self._path_params: dict[str, Any] | None = {}
        self.route_kwargs: dict[str, Any] = {}
        self.route_id: int | None = None
        self.state: dict[str, Any] = {}
        self.start_time = time.monotonic()
        self._body_reader = body_reader
        self._body: bytes | None = body
        self._body_source: Callable[[], bytes] | None = None
        self._multipart_source: Any = None
        self._query: dict[str, str] | None = None
        self._cookies: dict[str, str] | None = None
        self.app: Any = None

        path, _, raw_query = target.partition("?")
        self.path = urllib.parse.unquote(path) or "/"
        self.raw_query = raw_query

    @classmethod
    def _from_rust(cls, py_request: Any) -> Request:
        """Build from the Rust bridge object without re-parsing anything
        Rust already parsed: path/query/params come over as-is, headers /
        cookies / body materialize lazily on first access."""
        self = cls.__new__(cls)
        self.method = py_request.method
        self.version = "HTTP/1.1"
        self._headers = None
        self._raw_headers = None
        self.client_addr = None
        self._path_params = None  # lazy: dict(py_request.params) on access
        self.route_kwargs = {}
        self.route_id = py_request.route_id
        self.state = {}
        self.start_time = time.monotonic()
        self._body_reader = None
        self._body = None
        # Deferred: accessing py_request.body copies it out of Rust.
        self._body_source = lambda: bytes(py_request.body)
        self._query = None  # lazy via _raw_headers_source.query
        self._cookies = None
        self.app = None
        self.path = py_request.path
        self.raw_query = py_request.raw_query
        self._raw_headers_source = py_request
        self._multipart_source = py_request
        return self

    @property
    def headers(self) -> Headers:
        if self._headers is None:
            if self._raw_headers is not None:
                self._headers = Headers(self._raw_headers)
            elif self._raw_headers_source is not None:
                self._headers = Headers(
                    [(k, v) for k, v in self._raw_headers_source.headers])
            else:
                self._headers = Headers()
        return self._headers

    @headers.setter
    def headers(self, value: Headers) -> None:
        self._headers = value

    @property
    def path_params(self) -> dict[str, Any]:
        if self._path_params is None:
            source = self._raw_headers_source
            self._path_params = dict(source.params) if source is not None else {}
        return self._path_params

    @path_params.setter
    def path_params(self, value: dict[str, Any]) -> None:
        self._path_params = value

    @property
    def query(self) -> dict[str, str]:
        if self._query is None:
            source = self._raw_headers_source
            if source is not None:
                self._query = dict(source.query)
            else:
                self._query = {
                    k: v for k, v in urllib.parse.parse_qsl(
                        self.raw_query, keep_blank_values=True)
                }
        return self._query

    @query.setter
    def query(self, value: dict[str, str]) -> None:
        self._query = value

    @property
    def cookies(self) -> dict[str, str]:
        if self._cookies is None:
            cookie_header = self.headers.get("cookie", "")
            self._cookies = parse_cookies(cookie_header) if cookie_header else {}
        return self._cookies

    @cookies.setter
    def cookies(self, value: dict[str, str]) -> None:
        self._cookies = value

    @property
    def body(self) -> bytes:
        if self._body is None:
            self._body = self._body_source() if self._body_source else b""
            self._body_source = None
        return self._body

    @body.setter
    def body(self, value: bytes) -> None:
        self._body = value
        self._body_source = None

    @property
    def host(self) -> str | None:
        return self.headers.get("host")

    @property
    def content_type(self) -> str | None:
        return self.headers.get("content-type")

    def header(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name, default)

    def last_event_id(self) -> str | None:
        return self.headers.get("last-event-id")

    async def body_stream(self) -> AsyncIterator[bytes]:
        """Yield the request body in chunks (works buffered or streaming)."""
        if self._body_reader is not None:
            while True:
                chunk = await self._body_reader.read()
                if not chunk:
                    return
                yield chunk
        else:
            if self.body:
                yield self.body

    async def text(self, encoding: str = "utf-8") -> str:
        if self._body_reader is not None:
            chunks = [chunk async for chunk in self.body_stream()]
            return b"".join(chunks).decode(encoding)
        return self.body.decode(encoding)

    async def json(self) -> Any:
        return _json_loads(await self.text())

    def parts(self) -> list[Any]:
        """Parsed multipart parts (name, filename, content_type, data).

        On the Rust engine the body is parsed by the Rust core; on the
        Python engine by the streaming MultipartParser fed the buffered
        body. Same result shape either way (parity-tested). Buffered:
        for very large uploads use stream_body=True + MultipartParser.
        """
        if self._multipart_source is not None:
            return list(self._multipart_source.multipart())
        from .files import MultipartParser, Part

        content_type = self.content_type or ""
        boundary = _multipart_boundary(content_type)
        collected: list[Part] = []
        current: dict[str, Any] = {}

        def on_part(name: str, filename: str | None,
                    part_type: str | None) -> None:
            current.update(name=name, filename=filename,
                           content_type=part_type, data=bytearray())

        def on_data(chunk: bytes) -> None:
            current["data"].extend(chunk)

        def on_end() -> None:
            collected.append(Part(current["name"], current["filename"],
                                  current["content_type"],
                                  bytes(current["data"])))

        parser = MultipartParser(boundary, on_part, on_data, on_end)
        parser.feed(self.body)
        parser.finish()
        return collected

    async def multipart(self) -> AsyncIterator[tuple[str, str | None, str | None, bytes]]:
        """Yield (name, filename, content_type, data) per multipart part."""
        for part in self.parts():
            yield part.name, part.filename, part.content_type, part.data

    async def form(self) -> dict[str, str]:
        ctype = (self.content_type or "").split(";")[0].strip()
        if ctype != "application/x-www-form-urlencoded":
            raise ValueError("not a urlencoded form body")
        text = await self.text()
        return {k: v for k, v in urllib.parse.parse_qsl(text, keep_blank_values=True)}

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Request {self.method} {self.path}>"


class _BodyReader:
    """Reads a streaming request body from the connection."""

    def __init__(self, reader: asyncio.StreamReader, content_length: int | None,
                 chunked: bool) -> None:
        self._reader = reader
        self._remaining = content_length if content_length is not None else 0
        self._chunked = chunked
        self._chunk_remaining = 0
        self._done = False

    async def read(self, size: int = 65536) -> bytes:
        if self._done or size <= 0:
            return b""
        if self._chunked:
            return await self._read_chunked(size)
        if self._remaining <= 0:
            self._done = True
            return b""
        want = min(size, self._remaining)
        chunk = await self._reader.readexactly(want)
        self._remaining -= want
        if self._remaining == 0:
            self._done = True
        return chunk

    async def _read_chunked(self, size: int) -> bytes:
        if self._chunk_remaining == 0:
            line = await self._reader.readline()
            if not line:
                self._done = True
                return b""
            if not line.endswith(b"\r\n"):
                raise ValueError("bad chunk size line")
            try:
                chunk_len = int(line.strip().split(b";")[0], 16)
            except ValueError as exc:
                raise asyncio.InvalidStateError("bad chunk size") from exc
            if chunk_len == 0:
                # consume trailers
                while True:
                    trailer = await self._reader.readline()
                    if not trailer or trailer == b"\r\n":
                        break
                self._done = True
                return b""
            self._chunk_remaining = chunk_len
        want = min(size, self._chunk_remaining)
        chunk = await self._reader.readexactly(want)
        self._chunk_remaining -= want
        if self._chunk_remaining == 0:
            terminator = await self._reader.readexactly(2)
            if terminator != b"\r\n":
                raise ValueError("bad chunk terminator")
        return chunk


class Response:
    """A response: fixed body, or an async-iterable stream."""

    def __init__(self, body: bytes | str = b"", status: int = 200,
                 headers: dict[str, str] | None = None,
                 content_type: str | None = None) -> None:
        self.status = status
        self.headers: list[tuple[str, str]] = [(k, v) for k, v in (headers or {}).items()]
        self._set_cookies: list[str] = []
        self.body: bytes | None = None
        # The streaming body. Also exposed as .stream for compatibility;
        # that name is shared with the Response.stream() constructor, so
        # the typed internal attribute is _stream.
        self._stream: AsyncIterator[bytes] | None = None
        self.stream = None  # type: ignore[method-assign,assignment]
        if content_type:
            self.headers.append(("content-type", content_type))
        if isinstance(body, str):
            if content_type is None:
                self.headers.append(("content-type", "text/plain; charset=utf-8"))
            self.body = body.encode("utf-8")
        elif body:
            self.body = body
            if content_type is None:
                self.headers.append(("content-type", "application/octet-stream"))

    # -- construction helpers ---------------------------------------------
    @classmethod
    def json(cls, data: Any, status: int = 200,
             headers: dict[str, str] | None = None) -> Response:
        return cls(_json_dumps(data), status=status, headers=headers,
                   content_type="application/json")

    @classmethod
    def text(cls, value: str, status: int = 200,
             headers: dict[str, str] | None = None) -> Response:
        return cls(value, status=status, headers=headers)

    @classmethod
    def html(cls, value: str, status: int = 200,
             headers: dict[str, str] | None = None) -> Response:
        return cls(value, status=status, headers=headers,
                   content_type="text/html; charset=utf-8")

    @classmethod
    def redirect(cls, location: str, status: int = 302) -> Response:
        return cls(b"", status=status, headers={"location": location})

    @classmethod
    def stream(cls, source: AsyncIterator[bytes | str] | Callable[[], AsyncIterator[bytes | str]],
               status: int = 200, headers: dict[str, str] | None = None,
               content_type: str | None = None) -> Response:
        if callable(source):
            source = source()
        resp = cls(b"", status=status, headers=headers, content_type=content_type)
        resp.body = None
        resp._stream = _encode_stream(source)
        resp.stream = resp._stream  # type: ignore[method-assign,assignment]
        return resp

    @classmethod
    def empty(cls, status: int = 204, headers: dict[str, str] | None = None) -> Response:
        return cls(b"", status=status, headers=headers)

    # -- cookies -----------------------------------------------------------
    def set_cookie(self, name: str, value: str, *, path: str = "/", max_age: int | None = None,
                   http_only: bool = True, secure: bool = False,
                   same_site: str | None = None) -> None:
        parts = [f"{name}={urllib.parse.quote(value)}", f"Path={path}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if same_site:
            parts.append(f"SameSite={same_site}")
        if secure:
            parts.append("Secure")
        if http_only:
            parts.append("HttpOnly")
        self._set_cookies.append("; ".join(parts))

    def header(self, name: str) -> str | None:
        low = name.lower()
        for key, value in self.headers:
            if key.lower() == low:
                return value
        return None

    def __repr__(self) -> str:  # pragma: no cover
        kind = "stream" if self._stream else f"{len(self.body or b'')}b"
        return f"<Response {self.status} {kind}>"


async def _encode_stream(source: AsyncIterator[bytes | str]) -> AsyncIterator[bytes]:
    async for chunk in source:
        if isinstance(chunk, str):
            yield chunk.encode("utf-8")
        else:
            yield chunk


class HTTPServer:
    """The asyncio HTTP/1.1 server. One task per connection, no shared locks."""

    def __init__(self, app: Any, *, idle_timeout: float = 65.0,
                 header_timeout: float = 10.0) -> None:
        self.app = app
        self.idle_timeout = idle_timeout
        self.header_timeout = header_timeout
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self, host: str = "127.0.0.1", port: int = 8000,
                    *, reuse_port: bool = False) -> asyncio.AbstractServer:
        # reuse_port (SO_REUSEPORT, Unix) lets N worker processes share
        # the port; reuse_address alone does not.
        return await asyncio.start_server(
            self._handle_connection, host, port, limit=MAX_LINE,
            reuse_address=True, reuse_port=reuse_port or None,
        )

    def close_connections(self) -> None:
        """Force-close every live connection (shutdown / test teardown).

        Without this, Server.wait_closed() waits indefinitely for idle
        keep-alive or websocket connections whose handlers are blocked
        reading."""
        for writer in list(self._writers):
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle_connection(self, reader: asyncio.StreamReader,
                                 writer: asyncio.StreamWriter) -> None:
        app = self.app
        if not app.shedder.admit():
            try:
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\n"
                             b"Connection: close\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
            return
        self._writers.add(writer)
        try:
            keep_alive = True
            first = True
            while keep_alive:
                timeout = self.header_timeout if first else self.idle_timeout
                first = False
                try:
                    request = await asyncio.wait_for(
                        self._read_head(reader, writer), timeout=timeout)
                except (asyncio.TimeoutError, asyncio.IncompleteReadError,
                        ConnectionError, asyncio.LimitOverrunError):
                    break
                if request is None:
                    break

                keep_alive = self._wants_keep_alive(request)
                route, params, allowed = app.router.resolve(request.method, request.path)
                if route is None:
                    # No registered handler for this method+path. (A
                    # registered OPTIONS handler resolves above like any
                    # other method; this auto-OPTIONS is only a fallback.)
                    if request.method == "OPTIONS" and allowed:
                        response = Response.empty(200, headers={"allow": ", ".join(allowed)})
                    elif allowed:
                        from .errors import MethodNotAllowed
                        response = await self._error_response(
                            MethodNotAllowed(headers={"allow": ", ".join(allowed)}))
                    else:
                        from .errors import NotFound
                        response = await self._error_response(NotFound())
                    # The request body has not been consumed. Closing avoids
                    # treating its bytes as the next keep-alive request line.
                    response.headers.append(("connection", "close"))
                    await self._send(writer, request, response)
                    return

                streaming_body = getattr(route, "stream_body", False)
                request.path_params = params or {}
                if streaming_body:
                    keep_alive = False  # unread streamed bodies cannot be reused safely
                body_error = None
                if streaming_body:
                    try:
                        length, chunked = self._body_framing(request)
                        request._body_reader = _BodyReader(reader, length, chunked)
                    except ValueError:
                        body_error = "bad_body"
                else:
                    try:
                        body_cap = getattr(app, "max_body", DEFAULT_MAX_BODY)
                        route_cap = getattr(route, "max_size", None)
                        if route_cap is not None:
                            body_cap = max(body_cap, route_cap)
                        request.body = await self._read_body(reader, request, body_cap)
                    except asyncio.IncompleteReadError:
                        break
                    except _BodyTooLarge:
                        body_error = "too_large"
                    except ValueError:
                        body_error = "bad_body"
                if body_error:
                    from .errors import BadRequest, PayloadTooLarge
                    exc = PayloadTooLarge() if body_error == "too_large" else BadRequest()
                    response = await self._error_response(exc)
                    response.headers.append(("connection", "close"))
                    await self._send(writer, request, response)
                    return

                try:
                    response = await app.dispatch(request, route, reader, writer)
                except (ConnectionError, asyncio.IncompleteReadError):
                    return  # client went away mid-request / mid-websocket
                except Exception as exc:  # noqa: BLE001 - last-resort guard
                    # _dispatch_http maps handler errors itself; reaching
                    # here means debug re-raise, a failing error handler,
                    # or a websocket handler error. Never leak the task.
                    logger = getattr(app, "logger", None)
                    if logger is not None:
                        logger.error("dispatch_failed",
                                     error=f"{type(exc).__name__}: {exc}")
                    if getattr(route, "websocket", False):
                        return
                    response = Response.json(
                        {"error": "Internal Server Error"}, status=500)
                    response.headers.append(("connection", "close"))
                    with contextlib.suppress(ConnectionError, RuntimeError):
                        await self._send(writer, request, response)
                    return
                if response is None:  # connection was upgraded (websocket)
                    return
                if response._stream is not None:
                    keep_alive = False  # streamed until close for simplicity
                if not keep_alive and response.header("connection") is None:
                    response.headers.append(("connection", "close"))
                try:
                    await self._send(writer, request, response)
                except (ConnectionError, RuntimeError):
                    return
                if keep_alive and response._stream is None:
                    continue
                break
        finally:
            self._writers.discard(writer)
            app.shedder.release()
            with contextlib.suppress(Exception):
                writer.close()

    async def _error_response(self, exc: BaseException) -> Response:
        """Map an error through the app, awaiting async custom handlers."""
        translate_async = getattr(self.app, "translate_error_async", None)
        if translate_async is not None:
            result: Response = await translate_async(exc)
            return result
        result = self.app.translate_error(exc)
        return result

    # -- reading -----------------------------------------------------------
    async def _read_head(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> Request | None:
        line = await reader.readline()
        if not line:
            return None
        parts = line.strip().decode("latin-1").split(" ")
        if len(parts) != 3:
            await self._quick_error(writer, 400, "malformed request line")
            return None
        method, target, version = parts
        headers = Headers()
        count = 0
        while True:
            hline = await reader.readline()
            if not hline:
                return None
            if hline in (b"\r\n", b"\n"):
                break
            count += 1
            if count > MAX_HEADERS:
                await self._quick_error(writer, 400, "too many headers")
                return None
            name, _, value = hline.strip().decode("latin-1").partition(":")
            if not name:
                await self._quick_error(writer, 400, "bad header")
                return None
            headers.add(name.strip(), value.strip())
        if headers.get("expect", "").lower() == "100-continue":
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await writer.drain()
        return Request(method, target, version, headers,
                       client_addr=writer.get_extra_info("peername"))

    @staticmethod
    def _body_framing(request: Request) -> tuple[int | None, bool]:
        lengths = request.headers.get_all("content-length")
        encodings = request.headers.get_all("transfer-encoding")
        if len(lengths) > 1 or len(encodings) > 1 or (lengths and encodings):
            raise ValueError("conflicting request body framing")
        if encodings:
            if encodings[0].strip().lower() != "chunked":
                raise ValueError("unsupported transfer-encoding")
            return None, True
        if not lengths:
            return 0, False
        value = lengths[0].strip()
        if not value.isdigit():
            raise ValueError("invalid content-length")
        return int(value), False

    @classmethod
    def _content_length(cls, request: Request) -> int | None:
        return cls._body_framing(request)[0]

    @classmethod
    def _is_chunked(cls, request: Request) -> bool:
        return cls._body_framing(request)[1]

    async def _read_body(self, reader: asyncio.StreamReader, request: Request,
                         cap: int) -> bytes:
        if self._is_chunked(request):
            body_reader = _BodyReader(reader, None, True)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await body_reader.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise _BodyTooLarge()
                chunks.append(chunk)
            return b"".join(chunks)
        length = self._content_length(request) or 0
        if length > cap:
            raise _BodyTooLarge()
        if length == 0:
            return b""
        return await reader.readexactly(length)

    @staticmethod
    def _wants_keep_alive(request: Request) -> bool:
        connection = request.headers.get("connection", "").lower()
        if request.version == "HTTP/1.0":
            return "keep-alive" in connection
        return "close" not in connection

    # -- writing -----------------------------------------------------------
    async def _quick_error(self, writer: asyncio.StreamWriter, status: int,
                           message: str) -> None:
        body = _json_dumps({"error": message})
        writer.write(
            f"HTTP/1.1 {status} {REASONS.get(status, '')}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\nContent-Type: application/json\r\n\r\n".encode()
            + body)
        await writer.drain()

    async def _send(self, writer: asyncio.StreamWriter, request: Request,
                    response: Response) -> None:
        status_line = f"HTTP/1.1 {response.status} {REASONS.get(response.status, '')}\r\n"
        out: list[bytes] = [status_line.encode("latin-1")]
        seen = {name.lower() for name, _ in response.headers}
        out.append(b"server: darter\r\n")
        out.append(f"date: {_http_date()}\r\n".encode())

        is_head = request.method == "HEAD"
        no_body_status = 100 <= response.status < 200 or response.status in (204, 304)
        no_body = is_head or no_body_status
        chunked = (response._stream is not None and not no_body
                   and request.version == "HTTP/1.1")
        if response._stream is not None and not no_body:
            if chunked and "transfer-encoding" not in seen:
                out.append(b"transfer-encoding: chunked\r\n")
            elif not chunked and "connection" not in seen:
                out.append(b"connection: close\r\n")
        elif response._stream is None:
            body = response.body or b""
            if "content-length" not in seen and not no_body_status:
                out.append(f"content-length: {len(body)}\r\n".encode())

        for name, value in response.headers:
            out.append(f"{name}: {value}\r\n".encode("latin-1"))
        for cookie in response._set_cookies:
            out.append(f"set-cookie: {cookie}\r\n".encode())
        connection = request.headers.get("connection", "").lower()
        if "connection" not in seen:
            if request.version == "HTTP/1.0" or "close" in connection:
                out.append(b"connection: close\r\n")
            else:
                out.append(b"connection: keep-alive\r\n")
        out.append(b"\r\n")

        writer.write(b"".join(out))

        if no_body:
            await writer.drain()
            return

        if response._stream is not None:
            try:
                async for chunk in response._stream:
                    if not chunk:
                        continue
                    if chunked:
                        writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    else:
                        writer.write(chunk)
                    await writer.drain()
            finally:
                if chunked:
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            return

        body = response.body or b""
        if body and response.status not in (204, 304):
            writer.write(body)
        await writer.drain()


class _BodyTooLarge(Exception):
    pass


_DATE_CACHE: tuple[int, str] = (0, "")


def _http_date() -> str:
    """RFC 7231 Date header, recomputed at most once per second."""
    global _DATE_CACHE
    now = int(time.time())
    if _DATE_CACHE[0] != now:
        _DATE_CACHE = (now, formatdate(now, usegmt=True))
    return _DATE_CACHE[1]


def _multipart_boundary(content_type: str) -> str:
    if not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("content-type is not multipart/form-data")
    for param in content_type.split(";")[1:]:
        key, _, value = param.partition("=")
        if key.strip().lower() == "boundary" and value.strip().strip('"'):
            return value.strip().strip('"')
    raise ValueError("missing multipart boundary")
