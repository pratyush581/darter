"""SSE helpers.

Formatting runs in the Rust core when the wheel is installed
(``darter._core.sse_format``); the pure-Python formatter below is the
fallback and the parity reference.

A handler returns `sse_response(request, source)` where source yields
SSEEvent (or plain data / dicts); the framework formats the wire protocol.
`request.last_event_id()` gives the reconnect cursor so handlers can resume
exactly where the client left off.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ._json import dumps as _json_dumps
from .http import Request, Response

__all__ = ["SSEEvent", "sse_response"]

try:  # Rust-core SSE formatting, when the wheel is installed
    from ._core import sse_format as _rust_sse_format  # type: ignore[attr-defined,import-not-found]
except ImportError:  # pragma: no cover
    _rust_sse_format = None  # type: ignore[assignment]


@dataclass
class SSEEvent:
    data: Any = ""
    event: str | None = None
    id: str | int | None = None
    retry: int | None = None

    def format(self) -> str:
        if _rust_sse_format is not None:
            data = self.data
            if not isinstance(data, str):
                data = _json_dumps(data).decode()
            return _rust_sse_format(
                data, self.event,
                None if self.id is None else str(self.id), self.retry)
        out = ""
        if self.retry is not None:
            out += f"retry: {self.retry}\n"
        if self.event is not None:
            out += f"event: {self.event}\n"
        if self.id is not None:
            out += f"id: {self.id}\n"
        data = self.data
        if not isinstance(data, str):
            data = _json_dumps(data).decode()
        for line in data.split("\n"):
            out += f"data: {line}\n"
        return out + "\n"


def _format(item: Any) -> str:
    if isinstance(item, SSEEvent):
        return item.format()
    if isinstance(item, str):
        return SSEEvent(data=item).format()
    if isinstance(item, dict):
        return SSEEvent(data=_json_dumps(item).decode()).format()
    raise TypeError(f"cannot render {type(item).__name__} as an SSE event")


def sse_response(
    request: Request | None,
    source: AsyncIterator[Any],
    *,
    retry: int | None = None,
    keepalive: float | None = None,
) -> Response:
    """Builds the text/event-stream response for an async event source.

    retry: reconnect hint sent to the client (ms).
    keepalive: seconds between ':' comment pings (None disables).
    """
    async def stream() -> AsyncIterator[bytes]:
        if retry is not None:
            yield SSEEvent(retry=retry).format().encode()
        if keepalive is None:
            async for item in source:
                yield _format(item).encode()
        else:
            gen = source.__aiter__()

            async def next_item() -> Any:
                return await gen.__anext__()

            pending: asyncio.Task[Any] = asyncio.create_task(next_item())
            try:
                while True:
                    done, _ = await asyncio.wait((pending,), timeout=keepalive)
                    if not done:
                        yield b": keep-alive\n\n"
                        continue
                    try:
                        item = pending.result()
                    except StopAsyncIteration:
                        break
                    yield _format(item).encode()
                    pending = asyncio.create_task(next_item())
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    response = Response.stream(stream(), content_type="text/event-stream")
    response.headers.append(("cache-control", "no-cache"))
    response.headers.append(("x-accel-buffering", "no"))
    last_id = request.last_event_id() if request is not None else None
    if last_id is not None:
        response.headers.append(("x-last-event-id-seen", last_id))
    return response


SSEValue = SSEEvent | str | dict
