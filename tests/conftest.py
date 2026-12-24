"""Test harness: a raw-socket client for the real asyncio server."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import struct
from typing import Any

import darter


class Response:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    def json(self) -> Any:
        return json.loads(self.body)

    def text(self) -> str:
        return self.body.decode("utf-8")


class TestClient:
    __test__ = False  # not a pytest test class

    def __init__(self, app: darter.App) -> None:
        self.app = app
        self.port: int | None = None
        self._server: Any = None
        self._websockets: list[TestWs] = []

    # typing.Self needs 3.11+; the package supports 3.10.
    async def __aenter__(self) -> TestClient:  # noqa: PYI034
        self._server = await self.app.serve("127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        # Force-close anything a test left open: wait_closed() otherwise
        # waits forever for a websocket handler blocked in receive().
        # Tests should still close their sockets; this is the backstop
        # that keeps a forgotten close from hanging the whole suite.
        for ws in self._websockets:
            ws.writer.close()
        http_server = getattr(self.app, "_server", None)
        if http_server is not None:
            http_server.close_connections()
        app_shutdown = getattr(self.app, "shutdown", None)
        if app_shutdown is not None:
            await app_shutdown(timeout=0)
        else:
            scheduler = getattr(self.app, "scheduler", None)
            if scheduler is not None:
                await scheduler.stop()
        self._server.close()
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(self._server.wait_closed(), timeout=5)

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str = b"",
        json_body: Any = None,
    ) -> Response:
        headers = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            headers.setdefault("content-type", "application/json")
        if isinstance(body, str):
            body = body.encode()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        lines = [f"{method} {path} HTTP/1.1", "host: test", "connection: close"]
        if body:
            headers.setdefault("content-length", str(len(body)))
        for key, value in headers.items():
            lines.append(f"{key}: {value}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode() + body
        writer.write(payload)
        await writer.drain()
        try:
            # Fail fast instead of hanging the suite on a stuck server.
            raw = await asyncio.wait_for(reader.read(-1), timeout=10)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=5)
        return _parse_response(raw)

    async def websocket(self, path: str) -> TestWs:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        key = base64.b64encode(os.urandom(12)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\nhost: test\r\nupgrade: websocket\r\n"
            f"connection: Upgrade\r\nsec-websocket-key: {key}\r\n"
            "sec-websocket-version: 13\r\n\r\n"
        )
        writer.write(request.encode())
        await writer.drain()
        head = bytearray()

        async def read_head() -> None:
            while not bytes(head).endswith(b"\r\n\r\n"):
                head.extend(await reader.readexactly(1))

        await asyncio.wait_for(read_head(), timeout=10)
        head_text = bytes(head).decode()
        if "101" not in head_text.split("\r\n")[0]:
            writer.close()
            raise RuntimeError(f"handshake failed: {head_text}")
        ws = TestWs(reader, writer)
        self._websockets.append(ws)
        return ws


def _parse_response(raw: bytes) -> Response:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    if headers.get("transfer-encoding") == "chunked":
        body = _decode_chunked(body)
    if headers.get("content-length"):
        body = body[: int(headers["content-length"])]
    return Response(status, headers, body)


def _decode_chunked(body: bytes) -> bytes:
    out = bytearray()
    index = 0
    while index < len(body):
        line_end = body.index(b"\r\n", index)
        size = int(body[index:line_end].split(b";")[0], 16)
        if size == 0:
            break
        out.extend(body[line_end + 2: line_end + 2 + size])
        index = line_end + 2 + size + 2
    return bytes(out)


class TestWs:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def send_text(self, text: str, *, masked: bool = True) -> None:
        await self._send_frame(0x1, text.encode(), masked)

    async def send_binary(self, data: bytes, *, masked: bool = True) -> None:
        await self._send_frame(0x2, data, masked)

    async def send_close(self, code: int = 1000, reason: str = "") -> None:
        payload = struct.pack("!H", code) + reason.encode()
        await self._send_frame(0x8, payload, True)

    async def _send_frame(self, opcode: int, payload: bytes, masked: bool) -> None:
        header = bytearray()
        header.append(0x80 | opcode)
        length = len(payload)
        mask = os.urandom(4) if masked else b""
        header.append((0x80 if masked else 0) | length)
        if masked:
            header.extend(mask)
        self.writer.write(bytes(header))
        if masked:
            self.writer.write(bytes(a ^ b for a, b in zip(payload, mask * (len(payload) // 4 + 1))))
        else:
            self.writer.write(payload)
        await self.writer.drain()

    async def recv(self) -> tuple[int, bytes]:
        head = await self.reader.readexactly(2)
        opcode = head[0] & 0x0F
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        payload = await self.reader.readexactly(length) if length else b""
        return opcode, payload

    async def recv_text(self) -> str:
        opcode, payload = await self.recv()
        assert opcode == 0x1, f"expected text frame, got {opcode}"
        return payload.decode()

    async def close(self) -> None:
        if not self.writer.is_closing():
            with contextlib.suppress(ConnectionError, RuntimeError):
                await self.send_close()
            self.writer.close()
        with contextlib.suppress(ConnectionError, TimeoutError):
            await asyncio.wait_for(self.writer.wait_closed(), timeout=5)
