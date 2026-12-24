# Uploads and downloads

Uploads are files clients send you (usually as `multipart/form-data`); downloads are files you stream back.
Darter enforces size and type limits on uploads, and serves downloads with HTTP `Range` support so clients can resume and seek.

!!! tip "What this means"
    Declare the limits on the route — `max_size="10MB"`, `types=["image/*", ".pdf"]` — and oversized or wrong-type uploads are rejected before your handler runs. For downloads, one awaited `send_file(...)` handles streaming and partial content.

## Downloads first (the easy half)

```python
import darter

app = darter.App()

@app.get("/files/{name}")
async def download(request, name: str):
    return await darter.send_file(request, f"/data/{name}",
                                  filename=name, download=True)
# Range: bytes=5-9  -> 206, body bytes 5..9, content-range: bytes 5-9/<size>
```

!!! warning "Always `await` it"
    `send_file` is `async def`. Returning it un-awaited produces a `200` text response containing `"<coroutine object send_file at 0x...>"` — a classic silent bug. Write `return await darter.send_file(...)`.

| Option | Default | Meaning |
|---|---|---|
| `filename` | Basename of `path` | Name in the `Content-Disposition` header |
| `download` | `False` | `True` sends `attachment; filename="..."`; `False` sends no disposition (and ignores `filename`) |
| `media_type` | Guessed from extension | Override the `Content-Type` |
| `chunk_size` | `256 * 1024` | Streaming chunk size in bytes |

Range requests (`bytes=a-b`, `bytes=a-`, `bytes=-n`) get `206` with `content-range`; unsatisfiable or malformed ranges get `416`. Only the first range of a multi-range request is used, and there is no `If-Range`, `ETag`, or `Last-Modified` support. A missing file raises `FileNotFoundError` and surfaces as `500` — check existence yourself if you want a `404`.

## Uploads: buffered (the default)

Declare limits on the route and parse the body in the handler:

```python
@app.post("/upload", max_size="10MB", types=["image/*", ".pdf"])
async def upload(request):
    body = request.body            # already size- and type-checked
    return {"received": len(body)}
```

On a buffered route the framework enforces everything before your handler runs: body over the limit → `413`; `types` set but the request is not `multipart/form-data` → `415`; missing boundary → `400`; any file part failing the type rules → `415`. Non-file form fields are not type-checked. The app-wide buffered cap is `App(max_body=...)` (default 1 MiB); a route `max_size` can raise it for that route.

Size strings are binary units: `"10MB"` is 10485760 bytes, `"512KiB"` and `"1.5MB"` also work, a bare number is bytes. `darter.parse_size("10MB")` exposes the parser. Type rules starting with `.` match the filename extension; anything else is matched against the part's content type (`image/*`), case-insensitively. `darter.validate_type(content_type, filename, rules)` exposes that check.

## Uploads: streaming large files

Buffering a 500 MB upload in memory is a bad idea. With `stream_body=True` the body arrives in chunks via `request.body_stream()` — but then **the framework enforces nothing**: declarative `max_size`/`types` are skipped entirely, and you must wire the guard yourself.

```python
from darter.files import MultipartParser, UploadGuard

@app.post("/upload", stream_body=True, max_size="10MB",
          types=["image/*", ".pdf", ".txt"])
async def upload(request):
    boundary = (request.content_type or "").split("boundary=")[-1].strip().strip('"')
    guard = UploadGuard(darter.parse_size("10MB"), ["image/*", ".pdf", ".txt"])
    files: list[str] = []
    def on_part(name, filename, content_type):
        if filename is not None:
            guard.check_part_start(name, filename, content_type)
            files.append(filename)
    parser = MultipartParser(boundary, on_part,
                             lambda data: guard.check_bytes(len(data)),
                             lambda: None)
    async for chunk in request.body_stream():
        parser.feed(chunk)
    parser.finish()
    return {"stored": files}
```

`MultipartParser(boundary, on_part, on_data, on_end)` calls `on_part(name, filename, content_type)` at each part, `on_data(bytes)` for its content, and `on_end()` when it finishes; `parser.finish()` raises `BadRequest` on a malformed or unterminated body. `UploadGuard.check_part_start` raises `415` on a type mismatch and `check_bytes(count)` raises `413` once the running total exceeds the limit — in your real handler, `on_data` would also write the chunk to disk. Guard only parts with `filename is not None`, or plain text fields will be rejected as bad file types.

## Advanced / internals

- There is no `request.multipart()`, `request.files`, or `request.save_files()` helper. Manual `MultipartParser` wiring is the only upload API, in both modes.
- On a streaming route the connection is closed after the response (no keep-alive reuse), and any body you do not read is your problem.
- Without `stream_body=True`, `request.body_stream()` simply yields the buffered body as one chunk.

## Common mistakes

- **Forgetting `await` on `send_file`** — see the warning above; the response is a `200` containing the coroutine's repr.
- **Assuming `stream_body=True` keeps declarative enforcement.** It removes it. No `UploadGuard`, no limits.
- **Type-checking every part**, including text fields, in a streaming handler. Check `filename is not None` first.
- **Trusting the client-supplied filename as a path.** `f"/data/{name}"` is fine for a tutorial; in production, sanitise `name` so `../` cannot escape your directory.
