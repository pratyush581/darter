import asyncio

import pytest

from darter.files import MultipartParser
from darter.http import Headers, HTTPServer, Request, Response
from darter.sse import sse_response


def test_multipart_parser_accepts_incremental_chunks() -> None:
    parts: list[dict[str, object]] = []
    current: dict[str, object] = {}

    def on_part(name: str, filename: str | None, content_type: str | None) -> None:
        nonlocal current
        current = {"name": name, "filename": filename, "content_type": content_type, "data": bytearray()}
        parts.append(current)

    def on_data(data: bytes) -> None:
        current["data"].extend(data)  # type: ignore[union-attr]

    def on_end() -> None:
        pass

    body = (
        b'--x\r\ncontent-disposition: form-data; name="file"; filename="a.pdf"\r\n'
        b'content-type: application/pdf\r\n\r\nhello\r\n--x--\r\n'
    )
    parser = MultipartParser("x", on_part, on_data, on_end)
    for offset in range(0, len(body), 5):
        parser.feed(body[offset:offset + 5])
    parser.finish()

    assert parts == [{
        "name": "file",
        "filename": "a.pdf",
        "content_type": "application/pdf",
        "data": bytearray(b"hello"),
    }]


@pytest.mark.asyncio
async def test_sse_keepalive_does_not_cancel_pending_event() -> None:
    async def source():
        await asyncio.sleep(0.02)
        yield "ready"

    request = Request("GET", "/events", "HTTP/1.1", Headers())
    response = sse_response(request, source(), keepalive=0.002)
    chunks = [chunk async for chunk in response.stream]
    wire = b"".join(chunks)

    assert b": keep-alive\n\n" in wire
    assert b"data: ready\n\n" in wire


@pytest.mark.asyncio
async def test_http_head_and_no_content_statuses_suppress_body() -> None:
    class Writer:
        def __init__(self) -> None:
            self.data = bytearray()

        def write(self, data: bytes) -> None:
            self.data.extend(data)

        async def drain(self) -> None:
            pass

    server = HTTPServer(None)
    head_writer = Writer()
    await server._send(
        head_writer,
        Request("HEAD", "/", "HTTP/1.1", Headers()),
        Response(b"hello"),
    )
    assert b"content-length: 5\r\n" in head_writer.data
    assert not head_writer.data.endswith(b"hello")

    no_content_writer = Writer()
    await server._send(
        no_content_writer,
        Request("GET", "/", "HTTP/1.1", Headers()),
        Response(b"invalid", status=204),
    )
    assert not no_content_writer.data.endswith(b"invalid")
