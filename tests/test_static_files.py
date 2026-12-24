"""Static file serving + catch-all routes, both engines."""

from __future__ import annotations

import http.client
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import darter
from darter.router import Router
from darter.testing import TestClient


@pytest.fixture()
def site(tmp_path: Path) -> Path:
    root = tmp_path / "static"
    (root / "css").mkdir(parents=True)
    (root / "index.html").write_text("<h1>home</h1>")
    (root / "css" / "site.css").write_text("body { color: red; }")
    (root / "data.txt").write_text("0123456789")
    (tmp_path / "secret.txt").write_text("top secret")
    return root


def _app(site: Path) -> darter.App:
    app = darter.App(docs=False)
    app.static_files("/static", site)
    return app


def test_static_files_basic_and_index(site: Path) -> None:
    with TestClient(_app(site)) as client:
        resp = client.get("/static/css/site.css")
        assert resp.status_code == 200
        assert resp.text == "body { color: red; }"
        assert "text/css" in resp.headers["content-type"]
        assert resp.headers["cache-control"] == "public, max-age=3600"
        assert resp.headers["etag"]
        assert resp.headers["last-modified"]
        assert client.get("/static").text == "<h1>home</h1>"
        assert client.get("/static/").text == "<h1>home</h1>"
        assert client.get("/static/missing.txt").status_code == 404
        assert client.get("/static/css").status_code == 404  # no index
        head = client.head("/static/data.txt")
        assert head.status_code == 200
        assert head.content == b""


def test_static_files_traversal_blocked(site: Path) -> None:
    with TestClient(_app(site)) as client:
        for path in ("/static/../secret.txt",
                     "/static/%2e%2e/secret.txt",
                     "/static/css/../../secret.txt",
                     "/static/..%2fsecret.txt"):
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert b"top secret" not in resp.content


def test_static_files_symlink_escape_blocked(site: Path,
                                             tmp_path: Path) -> None:
    os.symlink(tmp_path / "secret.txt", site / "link.txt")
    with TestClient(_app(site)) as client:
        assert client.get("/static/link.txt").status_code == 404
    app = darter.App(docs=False)
    app.static_files("/static", site, follow_symlinks=True)
    with TestClient(app) as client:
        assert client.get("/static/link.txt").text == "top secret"


def test_static_files_conditional_and_range(site: Path) -> None:
    with TestClient(_app(site)) as client:
        first = client.get("/static/data.txt")
        etag = first.headers["etag"]
        assert client.get(
            "/static/data.txt",
            headers={"if-none-match": etag}).status_code == 304
        assert client.get(
            "/static/data.txt",
            headers={"if-none-match": "*"}).status_code == 304
        assert client.get(
            "/static/data.txt",
            headers={"if-modified-since":
                     first.headers["last-modified"]}).status_code == 304

        ranged = client.get("/static/data.txt",
                            headers={"range": "bytes=2-5"})
        assert ranged.status_code == 206
        assert ranged.text == "2345"
        assert ranged.headers["content-range"] == "bytes 2-5/10"

        # If-Range mismatch: full body, not the range.
        stale = client.get("/static/data.txt",
                           headers={"range": "bytes=2-5",
                                    "if-range": '"stale-etag"'})
        assert stale.status_code == 200
        assert stale.text == "0123456789"


def test_static_files_registration_errors(tmp_path: Path) -> None:
    app = darter.App(docs=False)
    with pytest.raises(ValueError, match="does not exist"):
        app.static_files("/static", tmp_path / "nope")
    with pytest.raises(ValueError, match="literal mount"):
        app.static_files("static", tmp_path)


def test_catchall_route_python_router() -> None:
    router = Router()
    catchall = router.add("/files/{file_path:path}", "GET", lambda: 1)
    param = router.add("/files/{name}", "GET", lambda: 2)
    literal = router.add("/files/logo.png", "GET", lambda: 3)
    route, params, _ = router.resolve("GET", "/files/a/b/c.txt")
    assert route is catchall and params == {"file_path": "a/b/c.txt"}
    route, params, _ = router.resolve("GET", "/files")
    assert route is catchall and params == {"file_path": ""}
    route, _, _ = router.resolve("GET", "/files/readme")
    assert route is param
    route, _, _ = router.resolve("GET", "/files/logo.png")
    assert route is literal
    with pytest.raises(ValueError, match="final segment"):
        router.add("/x/{rest:path}/tail", "GET", lambda: 4)
    with pytest.raises(ValueError, match="unknown path converter"):
        router.add("/x/{rest:int}", "GET", lambda: 5)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(not darter.App(docs=False).has_rust_core(),
                    reason="rust wheel not built")
def test_static_files_and_client_addr_rust_engine(site: Path,
                                                  tmp_path: Path) -> None:
    port = _free_port()
    script = tmp_path / "app_static.py"
    script.write_text(f"""
import darter

app = darter.App(docs=False)
app.health_route()
app.static_files("/static", {str(site)!r})

@app.get("/whoami")
async def whoami(request):
    return {{"client": request.client_addr[0] if request.client_addr
             else None, "version": request.version}}

app.run("127.0.0.1", {port})
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def get(path: str, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(
                (k.lower(), v) for k, v in resp.getheaders()), resp.read()
        finally:
            conn.close()

    try:
        deadline = time.time() + 20
        while True:
            try:
                if get("/healthz")[0] == 200:
                    break
            except OSError:
                pass
            if time.time() > deadline:
                raise AssertionError("rust server did not start")
            time.sleep(0.1)
        status, headers, body = get("/static/css/site.css")
        assert status == 200 and body == b"body { color: red; }"
        assert headers["etag"]
        assert get("/static/../secret.txt")[0] == 404
        assert get("/static")[2] == b"<h1>home</h1>"
        status, _, body = get("/static/data.txt",
                              {"range": "bytes=0-3"})
        assert status == 206 and body == b"0123"
        status, _, body = get("/whoami")
        assert b'"client":"127.0.0.1"' in body.replace(b" ", b"")
        assert b"HTTP/1.1" in body
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=20)
