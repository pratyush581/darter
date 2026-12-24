"""Smoke test: python examples/upload_service/smoke_test.py (also pytest)."""
import hashlib
import importlib.util
import os
import sys
import tempfile

os.environ.setdefault("UPLOAD_DIR", tempfile.mkdtemp())

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
_spec = importlib.util.spec_from_file_location(
    f"example_{os.path.basename(_HERE)}_app", os.path.join(_HERE, "app.py"))
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module  # dataclasses resolve via sys.modules
_spec.loader.exec_module(_module)
app = _module.app
from darter.testing import TestClient  # noqa: E402


def _multipart(filename: str, data: bytes, content_type: str):
    boundary = "smokeboundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n").encode() + data + (
        f"\r\n--{boundary}--\r\n").encode()
    return body, {"content-type":
                  f"multipart/form-data; boundary={boundary}"}


def run_checks() -> None:
    payload = b"# hello uploads\n" * 10
    with TestClient(app) as client:
        body, headers = _multipart("hello.md", payload, "text/markdown")
        resp = client.post("/upload", body=body, headers=headers)
        assert resp.status_code == 200, resp.text
        stored = resp.json()["stored"][0]
        assert stored["name"] == "hello.md"
        assert stored["size"] == len(payload)
        assert stored["sha256"] == hashlib.sha256(payload).hexdigest()
        assert client.get("/files").json() == [
            {"name": "hello.md", "size": len(payload)}]
        download = client.get("/files/hello.md")
        assert download.content == payload
        ranged = client.get("/files/hello.md",
                            headers={"range": "bytes=0-4"})
        assert ranged.status_code == 206 and ranged.content == payload[:5]
        # Wrong type rejected before the handler; traversal 404s.
        body, headers = _multipart("evil.exe", b"MZ",
                                   "application/octet-stream")
        assert client.post("/upload", body=body,
                           headers=headers).status_code == 415
        assert client.get("/files/..%2fapp.py").status_code == 404


if __name__ == "__main__":
    run_checks()
    print("upload_service example smoke: ok")
