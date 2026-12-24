"""File upload / download: the "dead easy" layer.

Uploads are declarative on the route:

    @app.post("/upload", stream_body=True, max_size="10MB",
              types=["image/*", ".pdf"])
    async def upload(request):
        async for name, filename, content_type, data in request.multipart():
            ...
        # or: parts = request.parts()

Type rules match content types with fnmatch ("image/*") or filename
extensions (".pdf"). Downloads get streaming, Range requests and
content-disposition from send_file().
"""

from __future__ import annotations

import asyncio
import fnmatch
import mimetypes
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from .errors import BadRequest, PayloadTooLarge, UnsupportedMediaType

if TYPE_CHECKING:
    from .http import Request, Response

__all__ = ["MultipartParser", "Part", "parse_size", "send_file", "validate_type"]


class Part(NamedTuple):
    """One parsed multipart part (same shape as the Rust core's)."""

    name: str
    filename: str | None
    content_type: str | None
    data: bytes


_SIZE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([kKmMgGtT]?)[iI]?[bB]?\s*$")
_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}


def parse_size(value: str | int) -> int:
    """parse_size("10MB") == 10485760; ints pass through."""
    if isinstance(value, int):
        return value
    match = _SIZE.match(str(value))
    if not match:
        raise ValueError(f"invalid size: {value!r}")
    number, unit = match.groups()
    return int(float(number) * _UNITS[unit.lower()])


def validate_type(content_type: str | None, filename: str | None,
                  rules: Sequence[str]) -> bool:
    """True if the file matches any rule: wildcard content type or extension."""
    for rule in rules:
        rule = rule.strip().lower()
        if rule.startswith("."):
            if filename and filename.lower().endswith(rule):
                return True
        elif content_type and fnmatch.fnmatch(content_type.lower(), rule):
            return True
    return False


def guess_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


# ---------------------------------------------------------------------------
# Multipart (pure-Python engine; on the Rust engine Request.parts() /
# multipart() and the upload guard parse in the Rust core instead)
# ---------------------------------------------------------------------------

class MultipartParser:
    """Streaming multipart parser: feed() chunks, parts arrive via callbacks.

    on_part(name, filename, content_type) -> called when a part starts;
    subsequent on_data(bytes) calls are that part's body; on_end() closes it.

    Chunks may split the input anywhere -- inside the boundary, the part
    headers, or the closing "--" -- the parser buffers until a decision is
    possible. A boundary-looking byte run inside a part body only ends the
    part when followed by "--", CRLF, or transport padding + CRLF (RFC
    2046); otherwise it is body data. Preamble before the first boundary
    and epilogue after the closing boundary are ignored.
    """

    # states: preamble -> after_delimiter -> headers -> body
    #         body -> after_delimiter -> ... -> done
    def __init__(self, boundary: str, on_part: Callable[..., Any],
                 on_data: Callable[[bytes], Any], on_end: Callable[[], Any]) -> None:
        if not boundary:
            raise ValueError("multipart boundary must not be empty")
        self.delimiter = b"--" + boundary.encode()
        self.on_part = on_part
        self.on_data = on_data
        self.on_end = on_end
        self._buffer = bytearray()
        self._search = b"\r\n" + self.delimiter
        self._state = "preamble"

    def feed(self, chunk: bytes) -> None:
        if self._state == "done":
            return  # epilogue
        self._buffer.extend(chunk)
        self._consume()

    def finish(self) -> None:
        if self._state != "done":
            self._consume()
        if self._state != "done":
            raise BadRequest("unterminated multipart body")

    # -- state machine ------------------------------------------------------
    def _consume(self) -> None:
        while True:
            if self._state == "preamble":
                if not self._consume_preamble():
                    return
            elif self._state == "after_delimiter":
                if not self._consume_after_delimiter():
                    return
            elif self._state == "headers":
                if not self._consume_headers():
                    return
            elif self._state == "body":
                if not self._consume_body():
                    return
            else:  # done
                self._buffer.clear()
                return

    def _consume_preamble(self) -> bool:
        """Skip to the first delimiter. False = need more bytes."""
        buffer = self._buffer
        index = buffer.find(self.delimiter)
        if index < 0:
            # Keep only a suffix that could be a partial delimiter.
            keep = len(self.delimiter) - 1
            if len(buffer) > keep:
                del buffer[:len(buffer) - keep]
            return False
        del buffer[:index + len(self.delimiter)]
        self._state = "after_delimiter"
        return True

    def _consume_after_delimiter(self) -> bool:
        """Just past "--boundary": expect "--" (close) or CRLF (next part),
        each optionally preceded by transport padding. False = need more."""
        buffer = self._buffer
        index = 0
        while index < len(buffer) and buffer[index] in b" \t":
            index += 1
        if index >= len(buffer):
            return False  # only padding so far; terminator may still come
        marker = buffer[index]
        if marker == 0x2D:  # '-': closing delimiter needs a second '-'
            if index + 1 >= len(buffer):
                return False
            if buffer[index + 1] != 0x2D:
                raise BadRequest("malformed multipart body")
            self._state = "done"
            buffer.clear()
            return True
        if marker == 0x0A:  # bare LF, tolerated
            del buffer[:index + 1]
            self._state = "headers"
            return True
        if marker == 0x0D:  # CR must be followed by LF
            if index + 1 >= len(buffer):
                return False
            if buffer[index + 1] != 0x0A:
                raise BadRequest("malformed multipart body")
            del buffer[:index + 2]
            self._state = "headers"
            return True
        raise BadRequest("malformed multipart body")

    def _consume_headers(self) -> bool:
        buffer = self._buffer
        if buffer[:2] == b"\r\n":  # part with no headers at all
            del buffer[:2]
            self.on_part("", None, None)
            self._state = "body"
            return True
        if buffer[:1] == b"\n":
            del buffer[:1]
            self.on_part("", None, None)
            self._state = "body"
            return True
        end = buffer.find(b"\r\n\r\n")
        if end < 0:
            # A trailing partial terminator (or a short header block) may
            # still complete with the next chunk.
            return False
        header_bytes = bytes(buffer[:end])
        del buffer[:end + 4]
        name, filename, content_type = _parse_part_headers(
            header_bytes.decode("utf-8", "replace"))
        self.on_part(name, filename, content_type)
        self._state = "body"
        return True

    def _consume_body(self) -> bool:
        """Emit body bytes up to the next real delimiter.

        False = need more bytes (safe prefix already emitted)."""
        buffer = self._buffer
        search = self._search
        offset = 0
        while True:
            index = buffer.find(search, offset)
            if index < 0:
                # Emit everything except a suffix that could be the start
                # of a delimiter split across chunks.
                safe = len(buffer) - (len(search) - 1)
                if safe > 0:
                    self.on_data(bytes(buffer[:safe]))
                    del buffer[:safe]
                return False
            verdict = self._delimiter_verdict(index + len(search))
            if verdict == "wait":
                # Boundary candidate at the buffer tail: emit the body
                # before it, keep the candidate until it can be judged.
                if index:
                    self.on_data(bytes(buffer[:index]))
                    del buffer[:index]
                return False
            if verdict == "data":
                offset = index + 1  # boundary look-alike; keep scanning
                continue
            # Real delimiter: body ends here, terminator is parsed next.
            if index:
                self.on_data(bytes(buffer[:index]))
            del buffer[:index + len(search)]
            self.on_end()
            self._state = "after_delimiter"
            return True

    def _delimiter_verdict(self, start: int) -> str:
        """Judge bytes after a "\r\n--boundary" candidate in the buffer:
        "real" (followed by -- / CRLF / padding+CRLF), "data" (anything
        else), or "wait" (buffer ends before the decision)."""
        buffer = self._buffer
        index = start
        while index < len(buffer) and buffer[index] in b" \t":
            index += 1
        if index >= len(buffer):
            return "wait"
        marker = buffer[index]
        if marker == 0x0A:
            return "real"
        if marker in (0x2D, 0x0D):  # '-' or CR: need the next byte
            if index + 1 >= len(buffer):
                return "wait"
            following = buffer[index + 1]
            if marker == 0x2D and following == 0x2D:
                return "real"
            if marker == 0x0D and following == 0x0A:
                return "real"
            return "data"
        return "data"


_HEADER_PARAM = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*("[^"]*"|[^;]*)')


def _parse_part_headers(text: str) -> tuple[str, str | None, str | None]:
    name, filename, content_type = "", None, None
    for line in text.split("\r\n"):
        lower = line.lower()
        if lower.startswith("content-disposition:"):
            for key, value in _HEADER_PARAM.findall(line.split(":", 1)[1]):
                value = value.strip().strip('"')
                if key.lower() == "name":
                    name = value
                elif key.lower() == "filename":
                    filename = value
        elif lower.startswith("content-type:"):
            content_type = line.split(":", 1)[1].strip()
    return name, filename, content_type


# ---------------------------------------------------------------------------
# Upload enforcement: size + type rules, checked while streaming
# ---------------------------------------------------------------------------

class UploadGuard:
    """Enforces max_size (whole request) and type rules per file part."""

    def __init__(self, max_size: int | None, rules: Sequence[str] | None) -> None:
        self.max_size = max_size
        self.rules = list(rules) if rules else None
        self.total = 0

    def check_part_start(self, name: str, filename: str | None,
                         content_type: str | None) -> None:
        if self.rules and not validate_type(content_type, filename, self.rules):
            raise UnsupportedMediaType(
                f"file {filename!r} ({content_type!r}) is not allowed")

    def check_bytes(self, count: int) -> None:
        self.total += count
        if self.max_size is not None and self.total > self.max_size:
            raise PayloadTooLarge(f"upload exceeds {self.max_size} bytes")


# ---------------------------------------------------------------------------
# Downloads: streaming files with ranges and content-disposition
# ---------------------------------------------------------------------------

async def send_file(request: Request, path: str, *,
                    filename: str | None = None,
                    media_type: str | None = None,
                    download: bool = False,
                    chunk_size: int = 256 * 1024,
                    headers: dict[str, str] | None = None,
                    honor_range: bool = True) -> Response:
    """Streaming file response. Honors a single `Range` header with
    206 (unless honor_range=False, e.g. a failed If-Range check).
    Extra ``headers`` (cache-control, etag, ...) merge over defaults."""
    from .http import Response  # local import to avoid cycles

    size = os.path.getsize(path)
    content_type = media_type or guess_type(path)
    headers = {"accept-ranges": "bytes", **(headers or {})}
    disposition_name = filename or os.path.basename(path)
    if download:
        headers["content-disposition"] = f'attachment; filename="{disposition_name}"'

    start, end = 0, size - 1
    status = 200
    range_header = request.headers.get("range") if honor_range else None
    if range_header:
        parsed = _parse_range(range_header, size)
        if parsed is None:
            response = Response(
                b"", status=416,
                headers={**headers,
                         "content-range": f"bytes */{size}"})
            return response
        start, end = parsed
        status = 206
        headers["content-range"] = f"bytes {start}-{end}/{size}"

    async def iterator() -> AsyncIterator[bytes]:
        # File I/O off the event loop; chunks are large (256 KiB default)
        # so the thread hop is amortized.
        handle = await asyncio.to_thread(open, path, "rb", buffering=0)
        try:
            await asyncio.to_thread(handle.seek, start)
            remaining = end - start + 1
            while remaining > 0:
                data = await asyncio.to_thread(
                    handle.read, min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data
        finally:
            await asyncio.to_thread(handle.close)

    length = end - start + 1 if status == 206 else size
    if length == 0:
        response = Response(b"", status=status, headers=headers,
                            content_type=content_type)
        response.body = b""
        return response
    response = Response.stream(iterator(), status=status, headers=headers,
                               content_type=content_type)
    return response


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    header = header.strip()
    if not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].split(",")[0].strip()
    match = re.match(r"^(\d*)-(\d*)$", spec)
    if not match:
        return None
    first, last = match.groups()
    if first == "" and last == "":
        return None
    if first == "":
        suffix = int(last)
        if suffix == 0:
            return None
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
        if last and end < start:
            return None
    if start >= size:
        return None
    end = min(end, size - 1)
    return start, end
