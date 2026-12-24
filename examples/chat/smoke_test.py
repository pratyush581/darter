"""Smoke test: python examples/chat/smoke_test.py (also run by pytest)."""
import importlib.util
import os
import sys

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
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        # Agent turn streams SSE tokens and ends with a status event.
        resp = client.post("/chat/demo", json={"prompt": "hello darter"})
        assert resp.status_code == 200, resp.text
        assert "event: token" in resp.text and "hello" in resp.text
        assert "event: status" in resp.text and "done" in resp.text
        # Declarative upload limits: .txt accepted, .exe rejected 415.
        body, headers = _multipart("notes.txt", b"hi", "text/plain")
        resp = client.post("/upload", body=body, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"stored": ["notes.txt"]}
        body, headers = _multipart("evil.exe", b"MZ",
                                   "application/octet-stream")
        resp = client.post("/upload", body=body, headers=headers)
        assert resp.status_code in (400, 413, 415), resp.status_code


if __name__ == "__main__":
    run_checks()
    print("chat example smoke: ok")
