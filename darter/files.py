"""File upload / download: the "dead easy" layer.

Uploads are declarative on the route:

    @app.post("/upload", stream_body=True, max_size="10MB",
              types=["image/*", ".pdf"])
    async def upload(request):
        async for name, filename, content_type, chunk in request.multipart():
            ...
        # or: files = await request.save_files("/data")

Type rules match content types with fnmatch ("image/*") or filename
extensions (".pdf"). Downloads get streaming, Range requests and
content-disposition from send_file().
"""

from __future__ import annotations

import fnmatch
import mimetypes
import os
import re
from typing import Any, AsyncIterator, Callable, Optional, Sequence

from .errors import BadRequest, PayloadTooLarge, UnsupportedMediaType

__all__ = ["parse_size", "validate_type", "send_file", "MultipartParser"]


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


def validate_type(content_type: Optional[str], filename: Optional[str],
                  rules: Sequence[str]) -> bool:
    """True if the file matches any rule: wildcard content type or extension."""
    for rule in rules:
        rule = rule.strip().lower()
        if rule.startswith("."):
            if filename and filename.lower().endswith(rule):
                return True
        elif content_type:
            if fnmatch.fnmatch(content_type.lower(), rule):
                return True
    return False


def guess_type(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


# ---------------------------------------------------------------------------
# Multipart (pure-Python engine; the Rust core has its own, faster, parser
# and PyRequest.multipart() uses it when the wheel is present)
# ---------------------------------------------------------------------------

class MultipartParser:
    """Streaming multipart parser: feed() chunks, parts arrive via callbacks.

    on_part(name, filename, content_type) -> called when a part starts;
    subsequent on_data(bytes) calls are that part's body; on_end() closes it.
    """

    def __init__(self, boundary: str, on_part: Callable[..., Any],
                 on_data: Callable[[bytes], Any], on_end: Callable[[], Any]) -> None:
        self.delimiter = b"--" + boundary.encode()
        self.on_part = on_part
        self.on_data = on_data
        self.on_end = on_end
        self._buffer = bytearray()
        self._tail = bytearray()
        self._search = b"\r\n" + self.delimiter
        self._state = "delimiter"  # delimiter | headers | body | done

    def feed(self, chunk: bytes) -> None:
        self._buffer.extend(chunk)
        self._consume()

    def finish(self) -> None:
        if self._state != "done":
            if self._buffer:
                self._consume()
            if self._state != "done":
                raise BadRequest("unterminated multipart body")

    def _consume(self) -> None:
        buffer = self._buffer
        while True:
            if self._state == "delimiter":
                index = buffer.find(self.delimiter)
                if index != 0:
                    if index < 0 and len(buffer) < len(self.delimiter) + 4:
                        return  # wait for more
                    raise BadRequest("malformed multipart body")
                del buffer[:len(self.delimiter)]
                if buffer[:2] == b"--":
                    self._state = "done"
                    buffer.clear()
                    return
                if buffer[:2] == b"\r\n":
                    del buffer[:2]
                self._state = "headers"
            elif self._state == "headers":
                end = buffer.find(b"\r\n\r\n")
                if end < 0:
                    return
                header_bytes = bytes(buffer[:end])
                del buffer[:end + 4]
                name, filename, content_type = _parse_part_headers(
                    header_bytes.decode("utf-8", "replace"))
                self.on_part(name, filename, content_type)
                self._state = "body"
                self._search = b"\r\n" + self.delimiter
            elif self._state == "body":
                # keep a suffix that could be a partial delimiter
                keep = len(self._search) - 1
                data = bytes(buffer)
                buffer.clear()
                self._tail.extend(data)
                index = self._tail.find(self._search)
                if index >= 0:
                    if index:
                        self.on_data(bytes(self._tail[:index]))
                    self.on_end()
                    del self._tail[:index + len(self._search)]
                    buffer.extend(self._tail)
                    self._tail.clear()
                    self._state = "delimiter"
                    continue
                # no delimiter yet: emit the safe prefix
                safe = len(self._tail) - keep
                if safe > 0:
                    self.on_data(bytes(self._tail[:safe]))
                    del self._tail[:safe]
                return
            else:
                return


def _parse_part_headers(text: str) -> tuple[str, Optional[str], Optional[str]]:
    name, filename, content_type = "", None, None
    for line in text.split("\r\n"):
        lower = line.lower()
        if lower.startswith("content-disposition:"):
            for param in line[20:].split(";"):
                param = param.strip()
                if "=" not in param:
                    continue
                key, _, value = param.partition("=")
                value = value.strip().strip('"')
                if key.strip().lower() == "name":
                    name = value
                elif key.strip().lower() == "filename":
                    filename = value
        elif lower.startswith("content-type:"):
            content_type = line[13:].strip()
    return name, filename, content_type


# ---------------------------------------------------------------------------
# Upload enforcement: size + type rules, checked while streaming
# ---------------------------------------------------------------------------

class UploadGuard:
    """Enforces max_size (whole request) and type rules per file part."""

    def __init__(self, max_size: Optional[int], rules: Optional[Sequence[str]]) -> None:
        self.max_size = max_size
        self.rules = list(rules) if rules else None
        self.total = 0

    def check_part_start(self, name: str, filename: Optional[str],
                         content_type: Optional[str]) -> None:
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

async def send_file(request: Any, path: str, *,
                    filename: Optional[str] = None,
                    media_type: Optional[str] = None,
                    download: bool = False,
                    chunk_size: int = 256 * 1024) -> Any:
    """Streaming file response. Honors a single `Range` header with 206."""
    from .http import Response  # local import to avoid cycles

    size = os.path.getsize(path)
    content_type = media_type or guess_type(path)
    headers: dict[str, str] = {"accept-ranges": "bytes"}
    disposition_name = filename or os.path.basename(path)
    if download:
        headers["content-disposition"] = f'attachment; filename="{disposition_name}"'

    start, end = 0, size - 1
    status = 200
    range_header = request.headers.get("range")
    if range_header:
        parsed = _parse_range(range_header, size)
        if parsed is None:
            response = Response(b"", status=416,
                                headers={"content-range": f"bytes */{size}"})
            return response
        start, end = parsed
        status = 206
        headers["content-range"] = f"bytes {start}-{end}/{size}"

    async def iterator() -> AsyncIterator[bytes]:
        with open(path, "rb", buffering=0) as handle:
            position = start
            handle.seek(position)
            remaining = end - start + 1
            while remaining > 0:
                data = handle.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    length = end - start + 1 if status == 206 else size
    if length == 0:
        response = Response(b"", status=status, headers=headers,
                            content_type=content_type)
        response.body = b""
        return response
    response = Response.stream(iterator(), status=status, headers=headers,
                               content_type=content_type)
    return response


def _parse_range(header: str, size: int) -> Optional[tuple[int, int]]:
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
