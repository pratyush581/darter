# Uploads and downloads

Uploads are files clients send you (usually as `multipart/form-data` — the
encoding browsers use for a form with a file picker: the body is split into
named *parts*, one per field/file); downloads are files you stream back.
Darter enforces size and type limits on uploads, and serves downloads with
HTTP `Range` support so clients can resume and seek.

!!! tip "What this means"
    Declare the limits on the route — `max_size="10MB"`, `types=["image/*", ".pdf"]` — and oversized or wrong-type uploads are rejected before your handler runs. For downloads, one awaited `send_file(...)` handles streaming and partial content.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Accept a small file (photo, PDF)? | Buffered route (the default): declare `max_size`/`types`, read the file with `request.parts()` — [example below](#uploads-buffered-the-default) |
| Accept a big file (video, backup) without loading it into memory? | `stream_body=True` + `MultipartParser` + `UploadGuard`, writing chunks to disk as they arrive — [streaming example](#uploads-streaming-large-files) |
| Limit size / file type? | `max_size="10MB"`, `types=["image/*", ".pdf"]` on the route. Too big → `413`, wrong type → `415`, before your handler runs (buffered mode) |
| Show upload progress? | There is no built-in progress callback. Count bytes in the streaming handler and publish them on a separate channel (status endpoint / SSE / websocket) — [progress](#upload-progress) |
| Let a user download a file? | `return await darter.send_file(request, path, filename=name, download=True)` |
| Resume a dropped download / seek in a video? | Nothing to write: `send_file` answers `Range: bytes=a-b` with `206` partial content automatically |

```mermaid
flowchart TD
    A[Client sends multipart body] --> B{stream_body=True?}
    B -->|no: buffered| C[Framework reads whole body<br/>into memory, checks max_size + types]
    C -->|too big| E413[413 Payload Too Large<br/>handler never runs]
    C -->|wrong type| E415[415 Unsupported Media Type<br/>handler never runs]
    C -->|ok| D["Your handler: request.parts()"]
    B -->|yes: streaming| F["Your handler reads chunks<br/>request.body_stream"]
    F --> G["You wire MultipartParser + UploadGuard<br/>and write chunks to disk"]
    G -->|guard trips| E2[413 / 415 raised in your handler]
```

Rule of thumb: **buffered** for files you would happily hold in memory
(avatars, documents — say under ~10–50 MB); **streaming** for anything
bigger, or when many users upload at once (buffered memory is per-request).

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
| `download` | `False` | `True` sends `attachment; filename="..."` (browser saves the file); `False` sends no disposition, so the browser displays it inline (and ignores `filename`) |
| `media_type` | Guessed from extension | Override the `Content-Type` |
| `chunk_size` | `256 * 1024` | Streaming chunk size in bytes — the file is read and sent piece by piece, never whole into memory |

### Range requests: resume and seek, for free

A `Range` header asks for *part* of a file: `bytes=5-9` (bytes 5–9),
`bytes=5-` (from 5 to the end), `bytes=-100` (the last 100 bytes).
Download managers use it to resume after a drop (`curl -C -` does this);
video players use it to seek. `send_file` handles all of it:

| Client sends | You get back |
|---|---|
| No `Range` | `200`, whole file, streamed in chunks |
| Satisfiable `Range` | `206 Partial Content`, `content-range: bytes a-b/<size>`, just those bytes |
| Unsatisfiable/malformed `Range` | `416`, `content-range: bytes */<size>`, empty body |

Only the first range of a multi-range request is used, and there is no
`If-Range`, `ETag`, or `Last-Modified` support (so no conditional
revalidation — clients re-download or range-resume). A missing file raises
`FileNotFoundError` and surfaces as `500` — check existence yourself if you
want a `404`:

```python
import os

@app.get("/files/{name}")
async def download(request, name: str):
    path = f"/data/{name}"
    if not os.path.isfile(path):
        raise darter.NotFound("no such file")
    return await darter.send_file(request, path, filename=name, download=True)
```

**Download progress bars** are the client's job: it counts bytes received.
Note `send_file` streams chunked without a `Content-Length`, so a browser
may show an indeterminate bar on a plain `200`; on a `206` the total size is
in `content-range`. If your UI needs an exact percentage up front, tell the
client the size yourself (e.g. from a metadata endpoint) — see
[Status](../status.md) for engine details.

## Uploads: buffered (the default)

Declare limits on the route; the framework checks them *before* your
handler runs, then you read the parsed parts:

```python
import darter

app = darter.App()

@app.post("/upload", max_size="10MB", types=["image/*", ".pdf"])
async def upload(request):
    saved = []
    for part in request.parts():            # parsed multipart parts
        if part.filename is None:           # plain form field, not a file
            continue
        saved.append({"field": part.name, "filename": part.filename,
                      "content_type": part.content_type,
                      "bytes": len(part.data)})
        # part.data is the file's bytes: write them where they belong
    return {"files": saved}
```

```bash
curl -F file=@photo.png -F note=hello localhost:8000/upload
# {"files": [{"field": "file", "filename": "photo.png",
#             "content_type": "image/png", "bytes": 12345}]}
```

`request.parts()` returns a list of parts, each with `.name` (the form
field), `.filename` (`None` for plain fields), `.content_type`, and `.data`
(the part's bytes). `async for name, filename, content_type, data in
request.multipart()` yields the same thing one part at a time. Both work on
the already-buffered body — they do **not** make a large upload streaming.

### What gets rejected, and when

| Situation | Status | Handler runs? |
|---|---|---|
| Body over the route `max_size` (or over `App(max_body=...)` when no route limit raises it) | `413` Payload Too Large | No |
| `types` set but the request is not `multipart/form-data` | `415` Unsupported Media Type | No |
| A file part fails the `types` rules | `415` | No |
| `multipart/form-data` with no boundary | `400` Bad Request | No |
| Everything fine | your return value | Yes |

Details that matter:

- The app-wide buffered cap is `App(max_body=...)` (default 1 MiB). A route
  `max_size` raises the read cap for that route; a route `max_size` smaller
  than `max_body` is still enforced exactly. Set `max_size` on every upload
  route — the 1 MiB default surprises people uploading phone photos.
- Size strings are binary units: `"10MB"` is 10485760 bytes, `"512KiB"` and
  `"1.5MB"` also work, a bare number is bytes. `darter.parse_size("10MB")`
  exposes the parser.
- Type rules starting with `.` match the filename extension; anything else
  is matched against the part's content type (`image/*`), case-insensitively.
  `darter.validate_type(content_type, filename, rules)` exposes that check.
  Non-file form fields are not type-checked.
!!! warning "Type checks trust the client"
    The content type and filename are whatever the client *claims* — Darter
    does not sniff the actual bytes. `types=["image/*"]` stops honest
    mistakes and casual abuse, not a renamed executable. If it matters,
    verify the file's real format yourself before serving it back, and
    never serve uploads from your own origin under a client-chosen name.

## Uploads: streaming large files

Buffering a 500 MB upload in memory is a bad idea — and with many users,
500 MB × concurrency. With `stream_body=True` the body arrives in chunks via
`request.body_stream()` and you write each chunk to disk as it lands. The
trade: **the framework enforces nothing** on a streaming route. Declarative
`max_size`/`types` are skipped entirely; you wire the guard yourself. That
is deliberate — only you know where the bytes go — but it means no guard, no
limits.

```python
import os
from pathlib import Path

import darter
from darter.files import MultipartParser, UploadGuard

UPLOAD_DIR = Path("/data/uploads")
progress: dict[str, int] = {}          # upload_id -> bytes received so far

@app.post("/upload/{upload_id}", stream_body=True)
async def upload(request, upload_id: str):
    boundary = (request.content_type or "").split("boundary=")[-1].strip().strip('"')
    guard = UploadGuard(darter.parse_size("500MB"), ["video/*", ".mp4"])
    handle = None
    files: list[str] = []

    def on_part(name, filename, content_type):
        nonlocal handle
        if filename is None:
            return                      # plain field: not a file, don't guard it
        guard.check_part_start(name, filename, content_type)   # 415 if wrong type
        safe = Path(filename).name     # strip any ../ the client sent
        handle = open(UPLOAD_DIR / safe, "wb")
        files.append(safe)

    def on_data(data):
        guard.check_bytes(len(data))    # 413 once over the limit
        progress[upload_id] = guard.total
        if handle is not None:
            handle.write(data)

    def on_end():
        nonlocal handle
        if handle is not None:
            handle.close()
            handle = None

    parser = MultipartParser(boundary, on_part, on_data, on_end)
    try:
        async for chunk in request.body_stream():
            parser.feed(chunk)
        parser.finish()                 # BadRequest if truncated/malformed
    finally:
        on_end()
    return {"stored": files, "bytes": guard.total}
```

How the pieces fit:

- `MultipartParser(boundary, on_part, on_data, on_end)` is a push parser:
  you `feed()` it chunks (any size, split anywhere), it calls
  `on_part(name, filename, content_type)` when a part starts,
  `on_data(bytes)` for its content, `on_end()` when it finishes.
  `parser.finish()` raises `BadRequest` on a malformed or unterminated body.
- `UploadGuard(max_bytes, rules)`: `check_part_start(...)` raises `415` on a
  type mismatch; `check_bytes(count)` raises `413` once the running total
  (`guard.total`) exceeds the limit. Guard only parts with
  `filename is not None`, or plain text fields get rejected as bad file types.
- Errors raised mid-stream (413/415 from the guard) abort the handler and
  become that error response; the partially-written file is yours to clean
  up (delete it in an `except`/`finally` if a half file would confuse you).
- On a streaming route the connection is closed after the response (no
  keep-alive reuse), and any body you do not read is your problem.
- Without `stream_body=True`, `request.body_stream()` simply yields the
  buffered body as one chunk.

## Upload progress

There is no `on_progress` callback, in either mode. What you can do:

- **Client-side bar (bytes sent):** the browser knows this itself
  (`XMLHttpRequest.upload.onprogress`, or your HTTP client's equivalent).
  Most "upload progress" UIs want exactly this and need no server help.
- **Server-side progress (bytes received / processed):** count in the
  streaming handler (the `progress` dict above, fed by `guard.total`) and
  publish it on a *separate* channel the client polls or subscribes to,
  keyed by an upload id the client chose:

```python
@app.get("/upload/{upload_id}/progress")
async def upload_progress(upload_id: str):
    return {"bytes_received": progress.get(upload_id, 0)}
```

  For a percentage you also need the total: the request's `Content-Length`
  header (`request.header("content-length")`) when the client sends one.
  Throttle updates (every chunk is far too often) and remember the dict is
  per-worker memory — with `workers > 1` the poll may land on a worker that
  never saw the upload. For multi-worker progress, put the counter in Redis
  or your database, or push over a websocket/SSE connection the client
  already holds.
- **Buffered mode has no meaningful progress**: by the time your handler
  runs, the body has fully arrived.

## Advanced / internals

- There is no `request.files` dict or `request.save_files()` helper.
  Buffered: `request.parts()` / `request.multipart()`. Streaming:
  `MultipartParser` + `UploadGuard` wired by hand, as above.
- Upload limits are per-route and per-app only; there is no per-user quota
  built in — count bytes per user in your handler (or middleware) if you
  need one.

## Common mistakes

- **Forgetting `await` on `send_file`** — see the warning above; the response is a `200` containing the coroutine's repr.
- **Assuming `stream_body=True` keeps declarative enforcement.** It removes it. No `UploadGuard`, no limits.
- **Type-checking every part**, including text fields, in a streaming handler. Check `filename is not None` first.
- **Trusting the client-supplied filename as a path.** `f"/data/{name}"` is fine for a tutorial; in production, sanitise `name` (`Path(name).name`) so `../` cannot escape your directory.
- **Hitting the 1 MiB default.** No `max_size` on the route means `App(max_body=...)` (1 MiB) applies — a phone photo 413s. Declare the limit you mean.
- **Treating `types=` as malware protection.** It checks claimed type/extension only; verify real content yourself.
