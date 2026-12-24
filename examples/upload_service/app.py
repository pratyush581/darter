"""Upload service: declarative limits, stored files, download with Range.

- ``POST /upload`` — buffered multipart; the route declares
  ``max_size="5MB"`` and ``types=[...]`` and the framework rejects
  oversize/wrong-type uploads (413/415 problem details) before the
  handler runs. Files land in ``$UPLOAD_DIR`` (default ``./uploads``
  next to this file) under a sanitised name; a JSON receipt returns
  name/size/sha256.
- ``GET /files/{name}`` — ``await darter.send_file(...)`` streams the
  file back with Range/206 support; path traversal is rejected.
- ``GET /files`` — list what is stored.

For files too large to buffer, use ``stream_body=True`` +
``MultipartParser``/``UploadGuard`` instead (see
docs/tutorial/uploads-downloads.md); declarative limits are not
enforced on streaming routes, the guard is.

Run:  python examples/upload_service/app.py
  or: darter run app:app --app-dir examples/upload_service --port 8000
Try:  curl -F file=@README.md localhost:8000/upload
      curl localhost:8000/files
      curl -O localhost:8000/files/README.md
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import darter

UPLOAD_DIR = Path(os.environ.get(
    "UPLOAD_DIR", str(Path(__file__).with_name("uploads"))))

app = darter.App(title="uploads")


def _safe_name(filename: str) -> str:
    # Basename only, conservative charset: no traversal, no surprises.
    name = Path(filename).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip(".")
    return name or "upload.bin"


@app.post("/upload", max_size="5MB",
          types=["text/*", "image/*", ".pdf", ".md"])
async def upload(request):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored = []
    for part in request.parts():
        if part.filename is None:
            continue  # plain form field, not a file
        name = _safe_name(part.filename)
        (UPLOAD_DIR / name).write_bytes(part.data)
        stored.append({
            "name": name,
            "size": len(part.data),
            "sha256": hashlib.sha256(part.data).hexdigest(),
            "download": f"/files/{name}",
        })
    if not stored:
        raise darter.BadRequest("no file part in upload")
    return {"stored": stored}


@app.get("/files")
async def list_files():
    if not UPLOAD_DIR.exists():
        return []
    return [{"name": p.name, "size": p.stat().st_size}
            for p in sorted(UPLOAD_DIR.iterdir()) if p.is_file()]


@app.get("/files/{name}")
async def download(request, name: str):
    path = (UPLOAD_DIR / _safe_name(name)).resolve()
    if UPLOAD_DIR.resolve() not in path.parents or not path.is_file():
        raise darter.NotFound(f"file {name!r} not found")
    return await darter.send_file(request, str(path), download=True)


if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
