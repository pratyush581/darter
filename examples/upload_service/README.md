# Upload service example

- `POST /upload` — buffered multipart with declarative
  `max_size="5MB"` + `types=[...]`; oversize/wrong-type uploads are
  rejected 413/415 **before** the handler runs. Receipt JSON carries
  name/size/sha256/download path.
- `GET /files` — list stored files. `GET /files/{name}` —
  `await darter.send_file(...)` download with Range/206; traversal
  rejected, names sanitised on store.
- Storage dir from `$UPLOAD_DIR` (default `./uploads` beside `app.py`).

```bash
python examples/upload_service/app.py
# or: darter run app:app --app-dir examples/upload_service --port 8000
curl -F file=@README.md localhost:8000/upload
curl localhost:8000/files
curl -O localhost:8000/files/README.md
python examples/upload_service/smoke_test.py
```

Files too large to buffer: `stream_body=True` + `MultipartParser` /
`UploadGuard` (declarative limits are not enforced on streaming
routes — the guard is). See
[`docs/tutorial/uploads-downloads.md`](../../docs/tutorial/uploads-downloads.md).
