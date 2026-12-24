"""Object storage: local disk and S3 behind one async API.

Write against :class:`LocalStorage` in dev, swap in
:class:`S3Storage` in prod — same methods, same key rules, same
presigned-URL shape.  No new dependencies: S3 requests and presigned
URLs are signed with stdlib SigV4 (``hmac``/``hashlib``) and sent
with ``urllib`` in a thread.

Beginner shape::

    from darter.storage import LocalStorage

    store = LocalStorage("uploads", secret="change-me")
    info = await store.put("avatars/u1.png", png_bytes,
                           content_type="image/png")
    data = await store.get("avatars/u1.png")
    url = store.presign_get("avatars/u1.png", expires_in=600)

Keys are ``/``-separated relative paths.  Absolute paths, ``..``,
backslashes, empty segments and NUL are rejected everywhere, and
local paths are additionally checked after symlink resolution — a
key can never escape the storage root.

Honest limits: S3 ``put`` buffers the object in memory (single-part
PUT, bounded by ``max_size``) and S3 ``stream`` yields chunks of the
fetched body; multipart upload for multi-GB objects is out of scope.
Local ``put``/``stream`` are truly streaming.  Presigned URLs are
bearer tokens until they expire — keep ``expires_in`` short.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "InvalidKey",
    "LocalStorage",
    "ObjectInfo",
    "ObjectNotFound",
    "ObjectTooLarge",
    "S3Storage",
    "Storage",
    "StorageError",
    "UnsupportedContentType",
    "validate_key",
]

_MAX_KEY = 1024
_DEFAULT_MAX_SIZE = 100 * 1024 * 1024
_CHUNK = 64 * 1024


class StorageError(Exception):
    """Base class for storage failures."""


class InvalidKey(StorageError, ValueError):
    """Key is absolute, traverses, or is otherwise unsafe."""


class ObjectNotFound(StorageError, KeyError):
    """No object at that key."""


class ObjectTooLarge(StorageError, ValueError):
    """Object exceeds the configured ``max_size``."""


class UnsupportedContentType(StorageError, ValueError):
    """Content type is not in the configured allowlist."""


@dataclass
class ObjectInfo:
    key: str
    size: int
    content_type: str
    etag: str | None = None
    modified_at: float | None = None


def validate_key(key: str) -> str:
    """Return ``key`` if safe, else raise :class:`InvalidKey`."""
    if not isinstance(key, str) or not key or len(key) > _MAX_KEY:
        raise InvalidKey(f"key must be 1..{_MAX_KEY} chars")
    if "\x00" in key or "\\" in key or key.startswith("/"):
        raise InvalidKey(f"unsafe storage key {key!r}")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidKey(
            f"unsafe storage key {key!r}: no empty, '.' or '..' segments")
    if parts[0] == ".darter-meta":
        raise InvalidKey("keys under .darter-meta/ are reserved")
    return key


def _check_content_type(content_type: str | None, key: str,
                        allowed: frozenset[str] | None) -> str:
    resolved = (content_type or mimetypes.guess_type(key)[0]
                or "application/octet-stream")
    resolved = resolved.split(";")[0].strip().lower()
    if allowed is not None and resolved not in allowed:
        raise UnsupportedContentType(
            f"content type {resolved!r} not allowed; "
            f"allowed: {sorted(allowed)}")
    return resolved


async def _collect(data: Any, max_size: int) -> bytes:
    """Buffer bytes / sync iterable / async iterable, size-bounded."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        body = bytes(data)
        if len(body) > max_size:
            raise ObjectTooLarge(f"object exceeds max_size={max_size}")
        return body
    chunks: list[bytes] = []
    total = 0
    if hasattr(data, "__aiter__"):
        async for chunk in data:
            total += len(chunk)
            if total > max_size:
                raise ObjectTooLarge(f"object exceeds max_size={max_size}")
            chunks.append(bytes(chunk))
    elif isinstance(data, Iterable):
        for chunk in data:
            total += len(chunk)
            if total > max_size:
                raise ObjectTooLarge(f"object exceeds max_size={max_size}")
            chunks.append(bytes(chunk))
    else:
        raise TypeError("data must be bytes or an iterable of bytes chunks")
    return b"".join(chunks)


@runtime_checkable
class Storage(Protocol):
    """The shared async API both backends implement."""

    async def put(self, key: str, data: Any,
                  content_type: str | None = None) -> ObjectInfo: ...
    async def get(self, key: str) -> bytes: ...
    async def delete(self, key: str) -> bool: ...
    async def exists(self, key: str) -> bool: ...
    async def info(self, key: str) -> ObjectInfo: ...
    async def list(self, prefix: str = "", *,
                   limit: int = 1000) -> list[ObjectInfo]: ...
    def presign_get(self, key: str, *, expires_in: int = 3600) -> str: ...
    def presign_put(self, key: str, *, expires_in: int = 3600,
                    content_type: str | None = None) -> str: ...


class _Metrics:
    def __init__(self) -> None:
        self.metrics: dict[str, int] = {
            "puts": 0, "gets": 0, "deletes": 0, "bytes_written": 0,
            "bytes_read": 0}


class LocalStorage(_Metrics):
    """Filesystem storage under ``root`` (created if missing).

    ``secret`` signs presigned URLs (required for presign/verify;
    at least 16 chars).  ``base_url`` is where your app serves the
    signed URLs from — wire a route that calls :meth:`verify_signed`
    then streams the object.  Writes are atomic (temp file + rename)
    and streamed, so a crash never leaves a torn object.
    """

    def __init__(self, root: str | Path, *,
                 max_size: int = _DEFAULT_MAX_SIZE,
                 allowed_content_types: Iterable[str] | None = None,
                 secret: str | bytes | None = None,
                 base_url: str = "/files") -> None:
        super().__init__()
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_size = max_size
        self._allowed = (frozenset(t.lower() for t in allowed_content_types)
                         if allowed_content_types is not None else None)
        self._secret = (secret.encode() if isinstance(secret, str)
                        else secret)
        if self._secret is not None and len(self._secret) < 16:
            raise ValueError("storage secret must be at least 16 bytes")
        self.base_url = base_url.rstrip("/")

    def _path(self, key: str) -> Path:
        validate_key(key)
        target = (self.root / key).resolve()
        if not target.is_relative_to(self.root):
            raise InvalidKey(f"key {key!r} escapes the storage root")
        return target

    def _meta_path(self, key: str) -> Path:
        return self.root / ".darter-meta" / (key + ".json")

    async def put(self, key: str, data: Any,
                  content_type: str | None = None) -> ObjectInfo:
        path = self._path(key)
        resolved_type = _check_content_type(content_type, key, self._allowed)
        # Check existing ancestors BEFORE mkdir: creating directories
        # through a symlinked parent would already write outside root.
        ancestor = path.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.resolve().is_relative_to(self.root):
            raise InvalidKey(f"key {key!r} escapes the storage root")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.parent.resolve().is_relative_to(self.root):
            raise InvalidKey(f"key {key!r} escapes the storage root")
        size, digest = await self._write_streaming(path, data)
        meta = {"content_type": resolved_type, "etag": digest}
        meta_path = self._meta_path(key)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        if not meta_path.parent.resolve().is_relative_to(self.root):
            raise InvalidKey("metadata path escapes the storage root")
        await asyncio.to_thread(
            meta_path.write_text, json.dumps(meta), "utf-8")
        self.metrics["puts"] += 1
        self.metrics["bytes_written"] += size
        return ObjectInfo(key, size, resolved_type, etag=digest,
                          modified_at=path.stat().st_mtime)

    async def _write_streaming(self, path: Path, data: Any) -> tuple[int, str]:
        fd, tmp_name = tempfile.mkstemp(dir=path.parent,
                                        prefix=".darter-tmp-")
        size, hasher = 0, hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as fh:
                async for chunk in _chunks(data):
                    size += len(chunk)
                    if size > self.max_size:
                        raise ObjectTooLarge(
                            f"object exceeds max_size={self.max_size}")
                    hasher.update(chunk)
                    await asyncio.to_thread(fh.write, chunk)
            os.replace(tmp_name, path)  # atomic on the same filesystem
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return size, hasher.hexdigest()

    async def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise ObjectNotFound(key)
        body = await asyncio.to_thread(path.read_bytes)
        self.metrics["gets"] += 1
        self.metrics["bytes_read"] += len(body)
        return body

    async def stream(self, key: str,
                     chunk_size: int = _CHUNK) -> AsyncIterable[bytes]:
        """Yield the object in chunks without loading it whole."""
        path = self._path(key)
        if not path.is_file():
            raise ObjectNotFound(key)
        self.metrics["gets"] += 1

        async def gen() -> AsyncIterable[bytes]:
            with path.open("rb") as fh:
                while True:
                    chunk = await asyncio.to_thread(fh.read, chunk_size)
                    if not chunk:
                        return
                    self.metrics["bytes_read"] += len(chunk)
                    yield chunk
        return gen()

    async def delete(self, key: str) -> bool:
        path = self._path(key)
        existed = path.is_file()
        if existed:
            await asyncio.to_thread(path.unlink)
            self._meta_path(key).unlink(missing_ok=True)
            self.metrics["deletes"] += 1
        return existed

    async def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    async def info(self, key: str) -> ObjectInfo:
        path = self._path(key)
        if not path.is_file():
            raise ObjectNotFound(key)
        stat = path.stat()
        content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        etag = None
        meta_path = self._meta_path(key)
        if meta_path.is_file():
            with _suppress():
                meta = json.loads(meta_path.read_text("utf-8"))
                content_type = meta.get("content_type", content_type)
                etag = meta.get("etag")
        return ObjectInfo(key, stat.st_size, content_type, etag=etag,
                          modified_at=stat.st_mtime)

    async def list(self, prefix: str = "", *,
                   limit: int = 1000) -> list[ObjectInfo]:
        """Objects under a directory-style prefix (``"avatars/"``),
        sorted by key, bounded by ``limit``."""
        limit = max(1, min(int(limit), 10000))
        if prefix:
            validate_key(prefix.rstrip("/"))
        base = (self.root / prefix).resolve() if prefix else self.root
        if not base.is_relative_to(self.root):
            raise InvalidKey("prefix escapes the storage root")
        found: list[ObjectInfo] = []
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if len(found) >= limit:
                    break
                if not path.is_file():
                    continue
                rel = path.relative_to(self.root).as_posix()
                if rel.startswith(".darter-meta/") or ".darter-tmp-" in rel:
                    continue
                if prefix and not rel.startswith(prefix):
                    continue
                found.append(await self.info(rel))
        return found

    # -- signed URLs ---------------------------------------------------
    def _require_secret(self) -> bytes:
        if self._secret is None:
            raise ValueError("LocalStorage(secret=...) is required to "
                             "sign/verify URLs")
        return self._secret

    def _signature(self, method: str, key: str, expires: int) -> str:
        msg = f"{method}\n{key}\n{expires}".encode()
        return hmac.new(self._require_secret(), msg,
                        hashlib.sha256).hexdigest()

    def presign_get(self, key: str, *, expires_in: int = 3600) -> str:
        return self._presign("GET", key, expires_in)

    def presign_put(self, key: str, *, expires_in: int = 3600,
                    content_type: str | None = None) -> str:
        # content_type accepted for API parity with S3; the local
        # token binds method+key+expiry (enforce type in your route).
        return self._presign("PUT", key, expires_in)

    def _presign(self, method: str, key: str, expires_in: int) -> str:
        validate_key(key)
        if not 1 <= expires_in <= 7 * 86400:
            raise ValueError("expires_in must be 1..604800 seconds")
        expires = int(time.time()) + expires_in
        sig = self._signature(method, key, expires)
        quoted = urllib.parse.quote(key, safe="/")
        return (f"{self.base_url}/{quoted}?method={method}"
                f"&expires={expires}&signature={sig}")

    def verify_signed(self, key: str, *, method: str, expires: int,
                      signature: str, now: float | None = None) -> bool:
        """Check a presigned token in your serving route."""
        try:
            validate_key(key)
        except InvalidKey:
            return False
        if (time.time() if now is None else now) > expires:
            return False
        expected = self._signature(method.upper(), key, int(expires))
        return hmac.compare_digest(expected, signature)


async def _chunks(data: Any) -> AsyncIterable[bytes]:
    if isinstance(data, (bytes, bytearray, memoryview)):
        yield bytes(data)
    elif hasattr(data, "__aiter__"):
        async for chunk in data:
            yield bytes(chunk)
    elif isinstance(data, Iterable):
        for chunk in data:
            yield bytes(chunk)
    else:
        raise TypeError("data must be bytes or an iterable of bytes chunks")


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> bool:
        return True


class S3Storage(_Metrics):
    """S3 (or S3-compatible, via ``endpoint``) storage, stdlib-only.

    Credentials are explicit (pass from env/config; never hard-code).
    ``transport`` is injectable for offline tests:
    ``(method, url, headers, body) -> (status, headers, body)``,
    sync or async.  The default transport is urllib in a thread.
    """

    def __init__(self, bucket: str, *, region: str = "us-east-1",
                 access_key: str, secret_key: str,
                 session_token: str | None = None,
                 endpoint: str | None = None,
                 max_size: int = _DEFAULT_MAX_SIZE,
                 allowed_content_types: Iterable[str] | None = None,
                 transport: Any = None, timeout: float = 30.0,
                 clock: Callable[[], float] = time.time) -> None:
        super().__init__()
        if not bucket or not access_key or not secret_key:
            raise ValueError("bucket, access_key and secret_key are required")
        self.bucket = bucket
        self.region = region
        self._access_key = access_key
        self._secret_key = secret_key
        self._session_token = session_token
        self.endpoint = endpoint.rstrip("/") if endpoint else None
        self.max_size = max_size
        self._allowed = (frozenset(t.lower() for t in allowed_content_types)
                         if allowed_content_types is not None else None)
        self._transport = transport
        self.timeout = timeout
        self._clock = clock

    # -- URL + SigV4 ----------------------------------------------------
    def _url(self, key: str = "") -> str:
        quoted = urllib.parse.quote(key, safe="/~")
        if self.endpoint:  # path-style (MinIO etc.)
            return f"{self.endpoint}/{self.bucket}/{quoted}" if key \
                else f"{self.endpoint}/{self.bucket}"
        host = f"{self.bucket}.s3.{self.region}.amazonaws.com"
        return f"https://{host}/{quoted}" if key else f"https://{host}"

    def _sign(self, method: str, url: str, headers: dict[str, str],
              payload_hash: str, query: dict[str, str],
              now: datetime) -> dict[str, str]:
        """Return headers with SigV4 Authorization added."""
        parsed = urllib.parse.urlparse(url)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        signed = {k.lower(): v.strip() for k, v in headers.items()}
        signed["host"] = parsed.netloc
        signed["x-amz-content-sha256"] = payload_hash
        signed["x-amz-date"] = amz_date
        if self._session_token:
            signed["x-amz-security-token"] = self._session_token
        names = ";".join(sorted(signed))
        canonical_headers = "".join(f"{k}:{signed[k]}\n" for k in sorted(signed))
        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}="
            f"{urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(query.items()))
        canonical = "\n".join([
            method, parsed.path or "/", canonical_query,
            canonical_headers, names, payload_hash])
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical.encode()).hexdigest()])
        key = _hmac(("AWS4" + self._secret_key).encode(), date_stamp)
        key = _hmac(key, self.region)
        key = _hmac(key, "s3")
        key = _hmac(key, "aws4_request")
        signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
        out = dict(headers)
        out.update({
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self._access_key}/{scope}, "
                f"SignedHeaders={names}, Signature={signature}"),
        })
        if self._session_token:
            out["x-amz-security-token"] = self._session_token
        return out

    async def _request(self, method: str, key: str = "",
                       body: bytes = b"", headers: dict[str, str] | None = None,
                       query: dict[str, str] | None = None
                       ) -> tuple[int, dict[str, str], bytes]:
        query = query or {}
        url = self._url(key)
        if query:
            url += "?" + urllib.parse.urlencode(
                query, quote_via=urllib.parse.quote)
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        signed = self._sign(method, self._url(key), headers or {},
                            hashlib.sha256(body).hexdigest(), query, now)
        if self._transport is not None:
            result = self._transport(method, url, signed, body)
            if hasattr(result, "__await__"):
                result = await result
            status, resp_headers, resp_body = result
            return int(status), {k.lower(): v for k, v in resp_headers.items()}, resp_body
        return await asyncio.to_thread(
            _urllib_request, method, url, signed, body, self.timeout)

    # -- API -------------------------------------------------------------
    async def put(self, key: str, data: Any,
                  content_type: str | None = None) -> ObjectInfo:
        validate_key(key)
        resolved = _check_content_type(content_type, key, self._allowed)
        body = await _collect(data, self.max_size)
        status, headers, resp = await self._request(
            "PUT", key, body, {"content-type": resolved})
        _raise_for_status(status, key, resp)
        self.metrics["puts"] += 1
        self.metrics["bytes_written"] += len(body)
        return ObjectInfo(key, len(body), resolved,
                          etag=headers.get("etag", "").strip('"') or None)

    async def get(self, key: str) -> bytes:
        validate_key(key)
        status, _, body = await self._request("GET", key)
        if status == 404:
            raise ObjectNotFound(key)
        _raise_for_status(status, key, body)
        self.metrics["gets"] += 1
        self.metrics["bytes_read"] += len(body)
        return body

    async def stream(self, key: str,
                     chunk_size: int = _CHUNK) -> AsyncIterable[bytes]:
        body = await self.get(key)  # buffered; see module docstring

        async def gen() -> AsyncIterable[bytes]:
            for i in range(0, len(body), chunk_size):
                yield body[i:i + chunk_size]
        return gen()

    async def delete(self, key: str) -> bool:
        validate_key(key)
        if not await self.exists(key):
            return False
        status, _, body = await self._request("DELETE", key)
        _raise_for_status(status, key, body)
        self.metrics["deletes"] += 1
        return True

    async def exists(self, key: str) -> bool:
        validate_key(key)
        status, _, _ = await self._request("HEAD", key)
        if status == 404:
            return False
        _raise_for_status(status, key, b"")
        return True

    async def info(self, key: str) -> ObjectInfo:
        validate_key(key)
        status, headers, _ = await self._request("HEAD", key)
        if status == 404:
            raise ObjectNotFound(key)
        _raise_for_status(status, key, b"")
        return ObjectInfo(
            key, int(headers.get("content-length", 0)),
            headers.get("content-type", "application/octet-stream"),
            etag=headers.get("etag", "").strip('"') or None)

    async def list(self, prefix: str = "", *,
                   limit: int = 1000) -> list[ObjectInfo]:
        limit = max(1, min(int(limit), 1000))  # S3 page cap
        if prefix:
            validate_key(prefix.rstrip("/"))
        query = {"list-type": "2", "max-keys": str(limit)}
        if prefix:
            query["prefix"] = prefix
        status, _, body = await self._request("GET", "", query=query)
        _raise_for_status(status, prefix, body)
        return _parse_list(body)

    # -- presigned URLs (SigV4 query auth, offline) ----------------------
    def presign_get(self, key: str, *, expires_in: int = 3600) -> str:
        return self._presign("GET", key, expires_in)

    def presign_put(self, key: str, *, expires_in: int = 3600,
                    content_type: str | None = None) -> str:
        return self._presign("PUT", key, expires_in, content_type)

    def _presign(self, method: str, key: str, expires_in: int,
                 content_type: str | None = None) -> str:
        validate_key(key)
        if not 1 <= expires_in <= 7 * 86400:
            raise ValueError("expires_in must be 1..604800 seconds (SigV4 max)")
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        url = self._url(key)
        parsed = urllib.parse.urlparse(url)
        signed_headers = {"host": parsed.netloc}
        if content_type:
            signed_headers["content-type"] = content_type
        names = ";".join(sorted(signed_headers))
        query = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self._access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires_in),
            "X-Amz-SignedHeaders": names,
        }
        if self._session_token:
            query["X-Amz-Security-Token"] = self._session_token
        canonical_headers = "".join(
            f"{k}:{signed_headers[k]}\n" for k in sorted(signed_headers))
        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}="
            f"{urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(query.items()))
        canonical = "\n".join([
            method, parsed.path or "/", canonical_query,
            canonical_headers, names, "UNSIGNED-PAYLOAD"])
        to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical.encode()).hexdigest()])
        key_bytes = _hmac(("AWS4" + self._secret_key).encode(), date_stamp)
        key_bytes = _hmac(key_bytes, self.region)
        key_bytes = _hmac(key_bytes, "s3")
        key_bytes = _hmac(key_bytes, "aws4_request")
        signature = hmac.new(key_bytes, to_sign.encode(),
                             hashlib.sha256).hexdigest()
        return f"{url}?{canonical_query}&X-Amz-Signature={signature}"


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _raise_for_status(status: int, key: str, body: bytes) -> None:
    if 200 <= status < 300:
        return
    detail = body[:500].decode("utf-8", "replace")
    raise StorageError(f"S3 request for {key!r} failed: HTTP {status} {detail}")


def _parse_list(body: bytes) -> list[ObjectInfo]:
    if not body:
        return []
    root = ET.fromstring(body)
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    contents = root.findall("s3:Contents", ns) or root.findall("Contents")
    out = []
    for node in contents:
        def text(tag: str) -> str:
            el = node.find(f"s3:{tag}", ns)
            if el is None:
                el = node.find(tag)
            return el.text if el is not None and el.text else ""
        out.append(ObjectInfo(
            key=text("Key"), size=int(text("Size") or 0),
            content_type=mimetypes.guess_type(text("Key"))[0]
            or "application/octet-stream",
            etag=text("ETag").strip('"') or None))
    return out


def _urllib_request(method: str, url: str, headers: dict[str, str],
                    body: bytes, timeout: float
                    ) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(
        url, data=body if method in ("PUT", "POST") else None,
        method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return (int(response.status),
                    {k.lower(): v for k, v in response.headers.items()},
                    response.read())
    except urllib.error.HTTPError as exc:
        return (int(exc.code),
                {k.lower(): v for k, v in exc.headers.items()}, exc.read())
