import darter
from darter.files import MultipartParser, parse_size, validate_type
from tests.conftest import TestClient


def test_parse_size():
    assert parse_size("10MB") == 10 * 1024 * 1024
    assert parse_size("512KiB") == 512 * 1024
    assert parse_size("1GB") == 1024 ** 3
    assert parse_size(2048) == 2048


def test_validate_type():
    assert validate_type("image/png", None, ["image/*"])
    assert not validate_type("application/json", None, ["image/*"])
    assert validate_type("application/pdf", "doc.pdf", ["image/*", ".pdf"])
    assert not validate_type("application/pdf", "doc.pdf", ["image/*"])


def test_multipart_parser_chunks():
    boundary = "X"
    received: list[tuple[str, str | None, str | None, bytearray]] = []

    def on_part(name: str, filename, content_type) -> None:
        received.append((name, filename, content_type, bytearray()))

    def on_data(data: bytes) -> None:
        received[-1][3].extend(data)

    parser = MultipartParser(boundary, on_part, on_data, lambda: None)
    body = (
        "--X\r\ncontent-disposition: form-data; name=\"note\"\r\n\r\n"
        "hello\r\n--X\r\n"
        "content-disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
        "content-type: image/png\r\n\r\n\x89PNG-data\r\n--X--\r\n"
    )
    for chunk in (body[:20], body[20:45], body[45:]):
        parser.feed(chunk.encode("latin-1"))
    parser.finish()
    assert received[0][0] == "note" and bytes(received[0][3]) == b"hello"
    assert received[1][1] == "a.png" and bytes(received[1][3]) == b"\x89PNG-data"


async def test_upload_with_size_and_type_control():
    app = darter.App()
    total_bytes = 0

    @app.post("/upload", max_size="10MB", types=["image/*", ".pdf"])
    async def upload(request):
        nonlocal total_bytes
        ctype = request.content_type or ""
        boundary = ctype.split("boundary=")[-1].strip().strip('"')
        guard = darter.files.UploadGuard(parse_size("10MB"), ["image/*", ".pdf"])

        def on_part(name, filename, content_type):
            guard.check_part_start(name, filename, content_type)

        def on_data(data):
            nonlocal total_bytes
            guard.check_bytes(len(data))
            total_bytes += len(data)

        parser = MultipartParser(boundary, on_part, on_data, lambda: None)
        async for chunk in request.body_stream():
            parser.feed(chunk)
        parser.finish()
        return {"ok": True, "bytes": total_bytes}

    async with TestClient(app) as client:
        # wrong type -> 415
        body = (
            "--B\r\ncontent-disposition: form-data; name=\"f\"; filename=\"x.exe\"\r\n"
            "content-type: application/x-msdownload\r\n\r\nMZ\r\n--B--\r\n"
        ).encode()
        response = await client.request(
            "POST", "/upload",
            headers={"content-type": "multipart/form-data; boundary=B"}, body=body)
        assert response.status == 415

        # right type -> 200
        body = (
            "--B\r\ncontent-disposition: form-data; name=\"f\"; filename=\"x.png\"\r\n"
            "content-type: image/png\r\n\r\nPNGDATA\r\n--B--\r\n"
        ).encode()
        response = await client.request(
            "POST", "/upload",
            headers={"content-type": "multipart/form-data; boundary=B"}, body=body)
        assert response.status == 200, response.body
        assert response.json()["bytes"] == 7


async def test_download_with_ranges_and_disposition(tmp_path):
    app = darter.App()
    file_path = tmp_path / "big.bin"
    file_path.write_bytes(b"0123456789" * 100)

    @app.get("/files/{name}")
    async def download(request):
        return await darter.send_file(request, str(file_path),
                                      filename="big.bin", download=True)

    async with TestClient(app) as client:
        response = await client.request("GET", "/files/big.bin")
        assert response.status == 200
        assert response.headers["content-disposition"].startswith('attachment; filename="big.bin"')
        assert len(response.body) == 1000

        response = await client.request("GET", "/files/big.bin",
                                        headers={"range": "bytes=5-9"})
        assert response.status == 206
        assert response.body == b"56789"
        assert response.headers["content-range"] == "bytes 5-9/1000"

        response = await client.request("GET", "/files/big.bin",
                                        headers={"range": "bytes=99999-"})
        assert response.status == 416
