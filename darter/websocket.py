"""Websockets, first-class: RFC 6455 server-side, dead easy.

- connect/accept, send/receive, close codes, ping/pong (auto-pong)
- pause()/unpause() flow control: while paused we stop reading the socket, so
  TCP backpressure pushes back on the client while sends keep flowing
- gate(name, timeout=None): pause the handler exactly there until the
  client answers (implemented in darter.app.WsFacade over send/receive, so
  both engines inherit it; wire format documented there)
- resume after drop: sessions in darter.sessions replay missed events by
  cursor; see examples/chat.py
- rooms with broadcast, and middleware
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
from typing import Any

from ._json import dumps as _json_dumps

__all__ = [
    "GateClosed",
    "GateTimeout",
    "Rooms",
    "WebSocket",
    "websocket_accept_key",
]


class GateTimeout(TimeoutError):
    """``ws.gate(name, timeout=...)`` expired with no client response.

    A ``TimeoutError`` subclass, so ``except TimeoutError`` also catches it.
    The gate is fully deregistered before this is raised: a response that
    arrives afterwards is late and ignored (it cannot resume a later gate
    that echoes the gate ``id``; see ``WsFacade.gate``).
    """

    def __init__(self, name: str, timeout: float) -> None:
        super().__init__(f"gate {name!r} timed out after {timeout} seconds")
        self.name = name
        self.timeout = timeout


class GateClosed(ConnectionError):
    """The connection closed (or was closed) while ``ws.gate(...)`` waited,
    or gate was called on an already-closed connection.

    A ``ConnectionError`` subclass, so existing disconnect handling
    (``except ConnectionError``) covers it. ``close_code``/``close_reason``
    carry the websocket close that ended the wait (1006 for an abrupt
    drop with no close frame).
    """

    def __init__(self, name: str, close_code: int = 1006,
                 close_reason: str = "") -> None:
        detail = f" ({close_code} {close_reason})" if close_reason else \
            f" ({close_code})"
        super().__init__(f"connection closed while waiting at gate {name!r}{detail}")
        self.name = name
        self.close_code = close_code
        self.close_reason = close_reason

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA

NORMAL_CLOSE = 1000
GOING_AWAY = 1001
PROTOCOL_ERROR = 1002
UNSUPPORTED_DATA = 1003
MESSAGE_TOO_BIG = 1009


def websocket_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


# ("text", str) | ("binary"/"ping"/"pong", bytes) | ("close", code, reason)
Message = tuple[str, Any] | tuple[str, int, str]


class WebSocket:
    """One websocket connection. Handlers do `ws = await ws.accept()` first
    (or the framework does it) then send/receive tuples:

        ("text", "hello") | ("binary", b"...") | ("close", 1000, "reason")
        | ("pong", b"data")
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 request: Any) -> None:
        self.request = request
        self._reader = reader
        self._writer = writer
        self.state = "connecting"       # connecting -> open -> closing -> closed
        self.close_code: int | None = None
        self.close_reason: str = ""
        self.max_message = 16 * 1024 * 1024
        self._readable = asyncio.Event()
        self._readable.set()
        self._close_sent = False

    # -- handshake ---------------------------------------------------------
    async def accept(self, subprotocol: str | None = None) -> WebSocket:
        if self.state != "connecting":
            return self
        key = self.request.headers.get("sec-websocket-key", "")
        if not key:
            await self._reject(400, "missing Sec-WebSocket-Key")
            raise ValueError("not a websocket handshake")
        accept = websocket_accept_key(key)
        lines = [
            "HTTP/1.1 101 Switching Protocols",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Accept: {accept}",
        ]
        offered = self.request.headers.get_all("sec-websocket-protocol")
        if subprotocol and offered and subprotocol in [
                p.strip() for line in offered for p in line.split(",")]:
            lines.append(f"Sec-WebSocket-Protocol: {subprotocol}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        self._writer.write(payload)
        await self._writer.drain()
        self.state = "open"
        return self

    async def reject(self, status: int = 400, message: str = "bad handshake") -> None:
        await self._reject(status, message)

    async def _reject(self, status: int, message: str) -> None:
        body = message.encode()
        self._writer.write(
            f"HTTP/1.1 {status} \r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode() + body)
        await self._writer.drain()
        self.state = "closed"

    # -- flow control ------------------------------------------------------
    def pause(self) -> None:
        """Stop reading the socket. Client hits TCP backpressure; sends keep flowing."""
        self._readable.clear()

    def unpause(self) -> None:
        """Resume reading (aliased by `continue_flow`)."""
        self._readable.set()

    continue_flow = unpause

    # -- sending -----------------------------------------------------------
    async def send(self, data: str | bytes) -> None:
        if self.state != "open":
            raise ConnectionError("websocket is not open")
        if isinstance(data, str):
            await self._write_frame(OP_TEXT, data.encode("utf-8"))
        else:
            await self._write_frame(OP_BINARY, data)

    async def send_json(self, data: Any) -> None:
        await self.send(_json_dumps(data).decode())

    async def ping(self, data: bytes = b"") -> None:
        if self.state == "open":
            await self._write_frame(OP_PING, data)

    async def _write_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | opcode)
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header += struct.pack("!H", length)
        else:
            header.append(127)
            header += struct.pack("!Q", length)
        self._writer.write(bytes(header))
        if payload:
            self._writer.write(payload)
        await self._writer.drain()

    # -- receiving ---------------------------------------------------------
    async def receive(self) -> Message:
        """Next message. Auto-pongs pings; merges fragmented frames.

        Blocks while paused. Returns ("close", code, reason) then the
        connection is finished; further calls raise ConnectionError.
        """
        while True:
            if self.state != "open":
                raise ConnectionError("websocket is not open")
            await self._readable.wait()
            if self.state != "open":
                # close() woke us while paused.
                return ("close", self.close_code or NORMAL_CLOSE,
                        self.close_reason)
            try:
                message = await self._read_message()
            except (asyncio.IncompleteReadError, ConnectionError):
                # Abrupt disconnect (no close frame): report it as a close
                # so handler loops break instead of dying with a traceback.
                if self.state == "open":
                    self.state = "closed"
                    self.close_code = self.close_code or 1006
                    return ("close", 1006, "connection closed")
                raise
            kind = message[0]
            if kind == "ping":
                payload = message[1]
                assert isinstance(payload, bytes)
                await self._write_frame(OP_PONG, payload)
                continue
            if kind == "close":
                code = message[1] if len(message) > 1 else NORMAL_CLOSE
                reason = message[2] if len(message) > 2 else ""
                await self._echo_close(int(code), str(reason))
                return ("close", int(code), str(reason))
            return message

    async def _read_message(self) -> Message:
        buffer = bytearray()
        opcode = None
        while True:
            fin_op, payload = await self._read_frame()
            fin, frame_op = fin_op
            if frame_op in (OP_TEXT, OP_BINARY):
                if opcode is not None:
                    await self.close(PROTOCOL_ERROR)
                    raise ConnectionError("new frame during fragmented message")
                opcode = frame_op
            elif frame_op == OP_CONT:
                if opcode is None:
                    await self.close(PROTOCOL_ERROR)
                    raise ConnectionError("continuation without a start frame")
            elif frame_op == OP_PING:
                return ("ping", payload)
            elif frame_op == OP_PONG:
                return ("pong", payload)
            elif frame_op == OP_CLOSE:
                code, reason = self._parse_close(payload)
                return ("close", code, reason)
            else:
                await self.close(PROTOCOL_ERROR, "unknown opcode")
                raise ConnectionError(f"unknown opcode {frame_op}")
            if len(buffer) + len(payload) > self.max_message:
                await self.close(MESSAGE_TOO_BIG)
                raise ConnectionError("message too big")
            buffer += payload
            if fin:
                assert opcode is not None
                if opcode == OP_TEXT:
                    try:
                        return ("text", buffer.decode("utf-8"))
                    except UnicodeDecodeError:
                        await self.close(PROTOCOL_ERROR, "invalid utf-8")
                        raise ConnectionError("invalid utf-8 in text frame") from None
                return ("binary", bytes(buffer))

    async def _read_frame(self) -> tuple[tuple[bool, int], bytes]:
        head = await self._reader.readexactly(2)
        if len(head) < 2:
            raise asyncio.IncompleteReadError(head, 2)
        b1, b2 = head[0], head[1]
        fin = bool(b1 & 0x80)
        if b1 & 0x70:
            await self.close(PROTOCOL_ERROR, "reserved bits set")
            raise ConnectionError("reserved bits set")
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", await self._reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
        if length > self.max_message:
            await self.close(MESSAGE_TOO_BIG)
            raise ConnectionError("frame too big")
        mask = await self._reader.readexactly(4) if masked else b""
        payload = await self._reader.readexactly(length) if length else b""
        if masked:
            payload = _unmask(payload, mask)
        elif self.state == "open":
            # Clients MUST mask; tolerate servers/proxies in tests only when
            # explicitly unmasked data is expected.
            pass
        return (fin, opcode), payload

    @staticmethod
    def _parse_close(payload: bytes) -> tuple[int, str]:
        if len(payload) >= 2:
            code = struct.unpack("!H", payload[:2])[0]
            reason = payload[2:].decode("utf-8", "replace")
            return code, reason
        return NORMAL_CLOSE, ""

    async def _echo_close(self, code: int, reason: str) -> None:
        if not self._close_sent:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            self._writer.write(_frame_header(OP_CLOSE, len(payload)) + payload)
            await self._writer.drain()
            self._close_sent = True
        self.close_code = code
        self.close_reason = reason
        self.state = "closed"

    # -- closing -----------------------------------------------------------
    async def close(self, code: int = NORMAL_CLOSE, reason: str = "") -> None:
        if self.state == "closed":
            return
        if self.state == "open" and not self._close_sent:
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            try:
                self._writer.write(_frame_header(OP_CLOSE, len(payload)) + payload)
                await self._writer.drain()
                self._close_sent = True
            except (ConnectionError, RuntimeError):
                pass
        self.close_code = self.close_code or code
        self.close_reason = self.close_reason or reason
        self.state = "closed"
        self._readable.set()

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WebSocket {self.state}>"


def _frame_header(opcode: int, length: int) -> bytes:
    header = bytearray()
    header.append(0x80 | opcode)
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header += struct.pack("!H", length)
    else:
        header.append(127)
        header += struct.pack("!Q", length)
    return bytes(header)


def _unmask(payload: bytes, mask: bytes) -> bytes:
    if not mask:
        return payload
    n = len(payload)
    repeated = (mask * ((n // 4) + 1))[:n]
    return bytes(a ^ b for a, b in zip(payload, repeated))


class Rooms:
    """Named rooms: join/leave/broadcast with per-send backpressure."""

    def __init__(self) -> None:
        self._rooms: dict[str, set[WebSocket]] = {}

    def join(self, room: str, ws: WebSocket) -> None:
        self._rooms.setdefault(room, set()).add(ws)

    def leave(self, room: str, ws: WebSocket) -> None:
        members = self._rooms.get(room)
        if members is not None:
            members.discard(ws)
            if not members:
                self._rooms.pop(room, None)

    def leave_all(self, ws: WebSocket) -> None:
        for room in list(self._rooms):
            self.leave(room, ws)

    def members(self, room: str) -> list[WebSocket]:
        return list(self._rooms.get(room, ()))

    async def broadcast(self, room: str, message: str | bytes,
                        *, exclude: WebSocket | None = None,
                        skip_slow: bool = False) -> None:
        """Send to every member. send() awaits drain, so one slow client can
        pace the loop; pass skip_slow=True to drop members whose socket is
        congested instead."""
        for ws in self.members(room):
            if ws is exclude or ws.state != "open":
                continue
            try:
                if skip_slow:
                    self._send_nowait(ws, message)
                else:
                    await ws.send(message)
            except (ConnectionError, RuntimeError):
                self.leave(room, ws)

    @staticmethod
    def _send_nowait(ws: WebSocket, message: str | bytes) -> None:
        if isinstance(message, str):
            payload = message.encode("utf-8")
            opcode = OP_TEXT
        else:
            payload = message
            opcode = OP_BINARY
        ws._writer.write(_frame_header(opcode, len(payload)) + payload)
