"""Modern-apps DX: background tasks, cookies, auth helpers, templates."""

from __future__ import annotations

import asyncio
import http.client
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

import darter
from darter import BackgroundTask, BackgroundTasks, Depends, Response
from darter.testing import TestClient
from tests.conftest import TestClient as AsyncTestClient


async def _wait_for(predicate, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


# -- background tasks ----------------------------------------------------------

async def test_background_param_runs_after_response_in_order() -> None:
    events: list[str] = []
    app = darter.App(docs=False)

    def sync_task() -> None:
        events.append("sync")

    async def async_task() -> None:
        events.append("async")

    @app.post("/signup")
    async def signup(background: BackgroundTasks):
        background.add_task(sync_task)
        background.add_task(async_task)
        events.append("handler")
        return {"ok": True}

    async with AsyncTestClient(app) as client:
        resp = await client.request("POST", "/signup")
        assert resp.status == 200
        await _wait_for(lambda: len(events) == 3)
    assert events == ["handler", "sync", "async"]


async def test_background_response_arg_and_failure_isolation() -> None:
    events: list[str] = []
    app = darter.App(docs=False)

    def boom() -> None:
        raise RuntimeError("task failed")

    @app.get("/")
    async def index():
        return Response.json(
            {"ok": True},
            background=[BackgroundTask(boom),
                        BackgroundTask(lambda: events.append("after"))])

    async with AsyncTestClient(app) as client:
        assert (await client.request("GET", "/")).status == 200
        await _wait_for(lambda: events == ["after"])


async def test_background_dropped_when_handler_raises() -> None:
    events: list[str] = []
    app = darter.App(docs=False)

    @app.get("/")
    async def index(background: BackgroundTasks):
        background.add_task(lambda: events.append("ran"))
        raise darter.BadRequest("nope")

    async with AsyncTestClient(app) as client:
        assert (await client.request("GET", "/")).status == 400
        await asyncio.sleep(0.2)
    assert events == []


async def test_background_after_stream_exhausted() -> None:
    events: list[str] = []
    app = darter.App(docs=False)

    async def stream():
        yield b"one"
        events.append("streamed")
        yield b"two"

    @app.get("/")
    async def index():
        return Response.stream(
            stream(), background=BackgroundTask(
                lambda: events.append("background")))

    async with AsyncTestClient(app) as client:
        resp = await client.request("GET", "/")
        assert resp.body == b"onetwo"
        await _wait_for(lambda: "background" in events)
    assert events == ["streamed", "background"]


async def test_app_background_immediate() -> None:
    events: list[str] = []
    app = darter.App(docs=False)

    @app.get("/")
    async def index():
        app.background(lambda value: events.append(value), "now")
        return {"ok": True}

    async with AsyncTestClient(app) as client:
        assert (await client.request("GET", "/")).status == 200
        await _wait_for(lambda: events == ["now"])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(not darter.App(docs=False).has_rust_core(),
                    reason="rust wheel not built")
def test_background_rust_engine(tmp_path) -> None:
    marker = tmp_path / "bg.txt"
    port = _free_port()
    script = tmp_path / "app_bg.py"
    script.write_text(f"""
import darter
from darter import BackgroundTasks

app = darter.App(docs=False)
app.health_route()

def write_marker():
    with open({str(marker)!r}, "w") as fh:
        fh.write("done")

@app.post("/signup")
async def signup(background: BackgroundTasks):
    background.add_task(write_marker)
    return {{"ok": True}}

app.run("127.0.0.1", {port})
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 20
        while True:
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=5)
                conn.request("GET", "/healthz")
                if conn.getresponse().status == 200:
                    conn.close()
                    break
                conn.close()
            except OSError:
                pass
            if time.time() > deadline:
                raise AssertionError("server did not start")
            time.sleep(0.1)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/signup")
        assert conn.getresponse().status == 200
        conn.close()
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert marker.read_text() == "done"
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=20)


# -- cookies -------------------------------------------------------------------

def test_cookie_set_delete_helpers() -> None:
    app = darter.App(docs=False)

    @app.get("/set")
    async def set_cookie():
        response = Response.json({"ok": True})
        response.set_cookie("session", "abc 123", max_age=60,
                            same_site="lax", secure=True)
        response.set_cookie("theme", "dark", path="/ui")
        return response

    @app.get("/delete")
    async def delete_cookie():
        return Response.json({"ok": True}).delete_cookie("session")

    with TestClient(app) as client:
        # Raw connection: TestResponse headers collapse duplicates.
        def raw_headers(path: str) -> list[str]:
            conn = http.client.HTTPConnection(
                "127.0.0.1", client.port, timeout=5)
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                resp.read()
                return [v for k, v in resp.getheaders()
                        if k.lower() == "set-cookie"]
            finally:
                conn.close()

        cookies = raw_headers("/set")
        assert len(cookies) == 2
        assert cookies[0].startswith("session=abc%20123")
        assert "Max-Age=60" in cookies[0]
        assert "SameSite=Lax" in cookies[0]
        assert "Secure" in cookies[0] and "HttpOnly" in cookies[0]
        assert cookies[1].startswith("theme=dark")
        assert "Path=/ui" in cookies[1]

        deleted = raw_headers("/delete")
        assert len(deleted) == 1
        assert deleted[0].startswith("session=;")
        assert "Max-Age=0" in deleted[0]
        assert "Expires=Thu, 01 Jan 1970" in deleted[0]


def test_cookie_validation() -> None:
    response = Response.json({})
    with pytest.raises(ValueError, match="invalid cookie name"):
        response.set_cookie("bad name", "x")
    with pytest.raises(ValueError, match="same_site"):
        response.set_cookie("ok", "x", same_site="sometimes")
    with pytest.raises(ValueError, match="secure=True"):
        response.set_cookie("ok", "x", same_site="none")


# -- auth dependency helpers -----------------------------------------------------

def test_api_key_and_bearer_dependencies() -> None:
    app = darter.App(docs=False)

    @app.get("/key")
    async def by_key(identity=Depends(  # noqa: B008
            darter.api_key_dependency(keys={"s3cret"}))):  # noqa: B008
        return {"identity": identity}

    async def check_token(token: str):
        return {"user": "ada"} if token == "good" else None

    @app.get("/bearer")
    async def by_bearer(user=Depends(  # noqa: B008
            darter.bearer_dependency(verify=check_token))):  # noqa: B008
        return user

    with TestClient(app) as client:
        assert client.get("/key").status_code == 401
        bad = client.get("/key", headers={"x-api-key": "wrong"})
        assert bad.status_code == 401
        assert bad.headers["content-type"] == "application/problem+json"
        ok = client.get("/key", headers={"x-api-key": "s3cret"})
        assert ok.status_code == 200
        assert ok.json() == {"identity": "s3cret"}

        assert client.get("/bearer").status_code == 401
        assert client.get(
            "/bearer",
            headers={"authorization": "Bearer bad"}).status_code == 401
        ok = client.get("/bearer",
                        headers={"authorization": "Bearer good"})
        assert ok.json() == {"user": "ada"}
        challenge = client.get("/bearer")
        assert "Bearer" in challenge.headers.get("www-authenticate", "")


# -- templates -------------------------------------------------------------------

def test_template_callable_engine_and_render() -> None:
    def engine(name: str, context: dict) -> str:
        return f"<h1>{name}: {context['user']}</h1>"

    app = darter.App(docs=False, templates=engine)

    @app.get("/")
    async def index(request):
        return app.render("index.html", {"user": "Ada"}, request=request)

    with TestClient(app) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.text == "<h1>index.html: Ada</h1>"
        assert "text/html" in resp.headers["content-type"]


def test_template_directory_without_jinja2_is_clear(tmp_path) -> None:
    try:
        import jinja2  # noqa: F401
        pytest.skip("jinja2 installed; directory engine would render")
    except ImportError:
        pass
    app = darter.App(docs=False, templates=str(tmp_path))
    with pytest.raises(RuntimeError, match="Jinja2 is not installed"):
        app.render("index.html", {})


def test_render_without_templates_is_clear() -> None:
    app = darter.App(docs=False)
    with pytest.raises(RuntimeError, match="no templates configured"):
        app.render("index.html", {})


def test_template_jinja2_if_installed(tmp_path) -> None:
    pytest.importorskip("jinja2")
    (tmp_path / "hello.html").write_text("<p>Hello {{ user }}!</p>")
    app = darter.App(docs=False, templates=str(tmp_path))
    response = app.render("hello.html", {"user": "<Ada>"})
    assert response.body == b"<p>Hello &lt;Ada&gt;!</p>"  # autoescape

