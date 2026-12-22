# Uploads & downloads

File upload and download are first-class: upload limits are declarative on the
route, multipart parsing is streaming, and downloads support Range requests and
`content-disposition`.

## Uploads

```python
import darter
from darter.files import MultipartParser, UploadGuard, parse_size

app = darter.App()

@app.post("/upload", stream_body=True, max_size="10MB",
          types=["image/*", ".pdf", ".txt"])
async def upload(request):
    ctype = request.content_type or ""
    boundary = ctype.split("boundary=")[-1].strip().strip('"')
    guard = UploadGuard(parse_size("10MB"), ["image/*", ".pdf", ".txt"])
    files: list[str] = []

    def on_part(name, filename, content_type):
        guard.check_part_start(name, filename, content_type)
        files.append(filename or name)

    parser = MultipartParser(boundary, on_part,
                             lambda data: guard.check_bytes(len(data)),
                             lambda: None)
    async for chunk in request.body_stream():
        parser.feed(chunk)
    parser.finish()
    return {"stored": files}
```

Contract:

- `max_size` accepts `int` bytes or a string such as `"10MB"`, `"512KiB"`,
  `"1GB"` (`parse_size`).
- `types` accepts content-type wildcards (`"image/*"`) or filename extensions
  (`".pdf"`). A file must match at least one rule; a mismatch is `415`.
- `stream_body=True` requests a streaming body. On the Rust core the body is
  pumped off the socket through a bounded channel in chunks, so a guard rejects
  an oversized upload partway through instead of after buffering the whole
  body. The connection is not reused after a streaming request.
- The route's `max_size` is enforced before the handler on buffered routes and
  while reading on streaming routes; an over-limit body is `413`.

`UploadGuard.check_part_start(name, filename, content_type)` validates a part
type, and `check_bytes(count)` accumulates the size and raises
`PayloadTooLarge` when the guard's limit is exceeded.

## Streaming multipart parser

`MultipartParser` works on arbitrary chunk boundaries; it does not buffer the
whole request. `feed(chunk)` pushes bytes, and `finish()` verifies the final
boundary. Each part invokes `on_part(name, filename, content_type)` then
`on_data(bytes)` calls and finally `on_end()`.

## Downloads

```python
@app.get("/files/{name}")
async def download(request, name: str):
    return await darter.send_file(
        request,
        f"/data/{name}",
        filename=name,
        download=True,
    )
```

`send_file` streams the file in chunks, sets `accept-ranges: bytes`, and
honors a single `Range` header with `206 Partial Content` and
`content-range`. An unsatisfiable range returns `416` with
`content-range: bytes */<size>`. `download=True` adds
`content-disposition: attachment; filename="..."`. `media_type` overrides the
MIME type guessed from the path. `chunk_size` controls the read granularity
(default 256 KiB).

Both engines stream the file in chunks and use chunked responses when the
total length is not fixed. Zero-copy file I/O (`sendfile`/`splice`) is not
implemented yet; the Python engine reads with `open(..., buffering=0)` and the
Rust core streams through its response body stream.
