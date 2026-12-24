"""Phase 4B battle-ready features (Python engine; Rust parity in
test_phase4_rust_parity.py)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Annotated

import pytest

import darter
from darter import Cookie, Depends, Header, Query
from darter.testing import TestClient
from tests.conftest import TestClient as AsyncTestClient

# -- 1. CORS -----------------------------------------------------------------

def _cors_app() -> darter.App:
    app = darter.App()
    app.add_cors(origins=["https://example.com"], credentials=True,
                 expose_headers=["x-total"], max_age=3600)

    @app.get("/items")
    async def items():
        return {"items": []}

    @app.get("/boom")
    async def boom():
        raise darter.HTTPError("nope", status=418)

    return app


def test_cors_preflight_and_actual() -> None:
    with TestClient(_cors_app()) as client:
        pre = client.request("OPTIONS", "/items", headers={
            "origin": "https://example.com",
            "access-control-request-method": "GET",
            "access-control-request-headers": "x-token, content-type",
        })
        assert pre.status_code == 204
        assert pre.headers["access-control-allow-origin"] == \
            "https://example.com"
        assert "GET" in pre.headers["access-control-allow-methods"]
        assert "x-token" in pre.headers["access-control-allow-headers"]
        assert pre.headers["access-control-allow-credentials"] == "true"
        assert pre.headers["access-control-max-age"] == "3600"
        assert "Origin" in pre.headers["vary"]
        assert "Access-Control-Request-Method" in pre.headers["vary"]

        actual = client.get("/items",
                            headers={"origin": "https://example.com"})
        assert actual.headers["access-control-allow-origin"] == \
            "https://example.com"
        assert actual.headers["access-control-expose-headers"] == "x-total"
        assert actual.headers["vary"] == "Origin"

        # Error responses carry CORS too (browsers can read the problem).
        err = client.get("/boom", headers={"origin": "https://example.com"})
        assert err.status_code == 418
        assert err.headers["access-control-allow-origin"] == \
            "https://example.com"

        # No Origin -> no CORS headers; plain OPTIONS still works.
        plain = client.request("OPTIONS", "/items")
        assert plain.status_code == 200
        assert "GET" in plain.headers["allow"]
        assert "access-control-allow-origin" not in \
            client.get("/items").headers


def test_cors_denied_origin_method_header() -> None:
    app = darter.App(cors={"origins": ["https://ok.example"],
                           "methods": ["GET"], "headers": ["x-token"]})

    @app.get("/x")
    async def x():
        return {}

    with TestClient(app) as client:
        denied = client.request("OPTIONS", "/x", headers={
            "origin": "https://evil.example",
            "access-control-request-method": "GET"})
        assert denied.status_code == 400
        assert denied.json()["title"] == "Bad Request"
        bad_method = client.request("OPTIONS", "/x", headers={
            "origin": "https://ok.example",
            "access-control-request-method": "DELETE"})
        assert bad_method.status_code == 400
        bad_header = client.request("OPTIONS", "/x", headers={
            "origin": "https://ok.example",
            "access-control-request-method": "GET",
            "access-control-request-headers": "x-secret"})
        assert bad_header.status_code == 400
        # Actual request from a denied origin: served, but no ACAO.
        actual = client.get("/x", headers={"origin": "https://evil.example"})
        assert actual.status_code == 200
        assert "access-control-allow-origin" not in actual.headers
        assert actual.headers["vary"] == "Origin"


def test_cors_allow_all_and_credentials_reflect() -> None:
    app = darter.App(cors=True)

    @app.get("/x")
    async def x():
        return {}

    with TestClient(app) as client:
        resp = client.get("/x", headers={"origin": "https://a.example"})
        assert resp.headers["access-control-allow-origin"] == "*"

    app2 = darter.App(cors={"origins": ["*"], "credentials": True})

    @app2.get("/x")
    async def x2():
        return {}

    with TestClient(app2) as client:
        resp = client.get("/x", headers={"origin": "https://a.example"})
        # Never "*" with credentials.
        assert resp.headers["access-control-allow-origin"] == \
            "https://a.example"


# -- 2. Security schemes ------------------------------------------------------

def test_security_api_key_enforcement_and_openapi() -> None:
    app = darter.App()
    app.add_security_scheme(
        "api_key", darter.api_key(verify=lambda key: {"key": key}
                                  if key == "s3cret" else None))

    @app.get("/me", security="api_key")
    async def me(request):
        return {"auth": request.state["auth"]}

    @app.get("/open")
    async def open_route():
        return {"ok": True}

    with TestClient(app) as client:
        missing = client.get("/me")
        assert missing.status_code == 401
        assert missing.headers["content-type"] == "application/problem+json"
        assert missing.json()["detail"] == "missing credentials"
        assert client.get("/me", headers={"x-api-key": "wrong"}
                          ).status_code == 401
        ok = client.get("/me", headers={"x-api-key": "s3cret"})
        assert ok.json() == {"auth": {"key": "s3cret"}}
        assert client.get("/open").status_code == 200
        schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["api_key"] == {
        "type": "apiKey", "name": "X-API-Key", "in": "header"}
    assert schema["paths"]["/me"]["get"]["security"] == [{"api_key": []}]
    assert "security" not in schema["paths"]["/open"]["get"]


def test_security_bearer_oauth2_doc_only_and_global() -> None:
    async def check(token: str):
        return "user-1" if token == "good" else False

    app = darter.App(security="bearer")
    app.add_security_scheme("bearer", darter.bearer(verify=check))
    app.add_security_scheme("oauth", darter.oauth2(
        authorization_url="https://idp.example/authorize",
        token_url="https://idp.example/token",
        scopes={"read": "read things"}))
    app.add_security_scheme("docs_only", darter.api_key(name="X-Doc"))

    @app.get("/a")
    async def a(request):
        return {"auth": request.state["auth"]}

    @app.get("/b", security=[{"oauth": ["read"]}])
    async def b():
        return {}

    @app.get("/c", security="docs_only")
    async def c():
        return {"ok": True}

    with TestClient(app) as client:
        assert client.get("/a").status_code == 401
        denied = client.get("/a", headers={"authorization": "Bearer bad"})
        assert denied.status_code == 401
        assert "Bearer" in denied.headers["www-authenticate"]
        assert client.get("/a", headers={"authorization": "Bearer good"}
                          ).json() == {"auth": "user-1"}
        # Documentation-only scheme: no enforcement.
        assert client.get("/c").status_code == 200
        schema = client.get("/openapi.json").json()
        docs = client.get("/docs").text
    assert schema["security"] == [{"bearer": []}]
    assert schema["components"]["securitySchemes"]["bearer"] == {
        "type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    oauth = schema["components"]["securitySchemes"]["oauth"]
    assert oauth["type"] == "oauth2"
    assert oauth["flows"]["authorizationCode"]["scopes"] == \
        {"read": "read things"}
    assert schema["paths"]["/b"]["get"]["security"] == [{"oauth": ["read"]}]
    assert "persistAuthorization" in docs


def test_security_depends_form_and_unknown_scheme() -> None:
    scheme = darter.bearer(verify=lambda token: token.upper())
    app = darter.App()

    @app.get("/who")
    async def who(user=Depends(scheme)):  # noqa: B008
        return {"user": user}

    @app.get("/broken", security="nope")
    async def broken():
        return {}

    with TestClient(app) as client:
        assert client.get("/who").status_code == 401
        assert client.get("/who", headers={"authorization": "Bearer abc"}
                          ).json() == {"user": "ABC"}
        assert client.get("/broken").status_code == 500


# -- 3. DI teardown + nesting --------------------------------------------------

def test_di_generator_teardown_order_and_error() -> None:
    events: list[str] = []

    def outer():
        events.append("outer-in")
        yield "outer"
        events.append("outer-out")

    async def inner(outer_value=Depends(outer)):  # noqa: B008
        events.append(f"inner-in:{outer_value}")
        try:
            yield "inner"
        finally:
            events.append("inner-out")

    app = darter.App()

    @app.get("/ok")
    async def ok(value=Depends(inner)):  # noqa: B008
        events.append("handler")
        return {"value": value}

    @app.get("/fail")
    async def fail(value=Depends(inner)):  # noqa: B008
        raise darter.HTTPError("boom", status=418)

    with TestClient(app) as client:
        assert client.get("/ok").json() == {"value": "inner"}
        assert events == ["outer-in", "inner-in:outer", "handler",
                          "inner-out", "outer-out"]
        events.clear()
        assert client.get("/fail").status_code == 418
        assert events == ["outer-in", "inner-in:outer",
                          "inner-out", "outer-out"]


def test_di_nested_cache_header_and_provider() -> None:
    calls = {"db": 0}

    class Settings:
        pass

    def get_db(x_tenant: Annotated[str, Header()] = "acme"):
        calls["db"] += 1
        return {"tenant": x_tenant}

    def get_service(db=Depends(get_db), settings: Settings = Depends(Settings)):  # noqa: B008
        return {"db": db, "settings": settings}

    app = darter.App()
    app.provide(Settings, Settings, scope="app")

    @app.get("/svc")
    async def svc(service=Depends(get_service),  # noqa: B008
                  db=Depends(get_db)):  # noqa: B008
        return {"tenant": service["db"]["tenant"],
                "same_db": service["db"] is db}

    with TestClient(app) as client:
        resp = client.get("/svc", headers={"x-tenant": "globex"})
        assert resp.json() == {"tenant": "globex", "same_db": True}
        assert calls["db"] == 1  # per-request cache shared by nesting


def test_di_scopes_teardown_and_cycle() -> None:
    events: list[str] = []

    class AppSvc:
        pass

    def make_app_svc():
        events.append("app-in")
        yield AppSvc()
        events.append("app-out")

    class ReqSvc:
        pass

    async def make_req_svc():
        events.append("req-in")
        yield ReqSvc()
        events.append("req-out")

    app = darter.App()
    app.provide(AppSvc, make_app_svc, scope="app")
    app.provide(ReqSvc, make_req_svc, scope="request")

    @app.get("/x")
    async def x(app_svc: AppSvc, req_svc: ReqSvc):
        return {"ok": True}

    def cycle_a(b=Depends(lambda: None)):  # noqa: B008
        return b

    def cycle_b(a=Depends(cycle_a)):  # noqa: B008
        return a

    cycle_a.__defaults__ = (Depends(cycle_b),)

    @app.get("/cycle")
    async def cycle(value=Depends(cycle_a)):  # noqa: B008
        return {"value": value}

    with TestClient(app) as client:
        assert client.get("/x").status_code == 200
        assert events == ["app-in", "req-in", "req-out"]
        assert client.get("/x").status_code == 200
        assert events == ["app-in", "req-in", "req-out",
                          "req-in", "req-out"]
        assert client.get("/cycle").status_code == 500
    # App-scope teardown ran on shutdown (TestClient exit).
    assert events[-1] == "app-out"


# -- 4. Header / cookie / query injection -------------------------------------

def test_header_cookie_query_injection() -> None:
    app = darter.App()

    @app.get("/me")
    async def me(
        x_token: Annotated[str, Header()],
        x_limit: Annotated[int, Header(default=5)],
        session: Annotated[str | None, Cookie(default=None)],
        q: Annotated[str, Query(alias="search")] = "all",
        tags: Annotated[list[str], Header(default=[], alias="x-tags")] = None,  # type: ignore[assignment]
    ):
        return {"token": x_token, "limit": x_limit, "session": session,
                "q": q, "tags": tags}

    @app.get("/default-form")
    async def default_form(x_count: int = Header(),  # noqa: B008
                           theme: str = Cookie("light")):  # noqa: B008
        return {"count": x_count, "theme": theme}

    with TestClient(app) as client:
        resp = client.get("/me?search=hi", headers={
            "x-token": "abc", "x-limit": "9", "x-tags": "a, b",
            "cookie": "session=xyz"})
        assert resp.json() == {"token": "abc", "limit": 9,
                               "session": "xyz", "q": "hi",
                               "tags": ["a", "b"]}
        resp = client.get("/me", headers={"x-token": "abc"})
        assert resp.json()["limit"] == 5
        assert resp.json()["session"] is None

        missing = client.get("/me")
        assert missing.status_code == 422
        body = missing.json()
        assert body["errors"][0]["loc"] == ["header", "x-token"]
        assert "x-token" in body["detail"]

        bad = client.get("/me", headers={"x-token": "a", "x-limit": "many"})
        assert bad.status_code == 422
        assert bad.json()["errors"][0]["loc"] == ["header", "x-limit"]

        assert client.get("/default-form",
                          headers={"x-count": "3"}).json() == \
            {"count": 3, "theme": "light"}
        schema = client.get("/openapi.json").json()
    params = {(p["name"], p["in"]): p
              for p in schema["paths"]["/me"]["get"]["parameters"]}
    assert params[("x-token", "header")]["required"] is True
    assert params[("session", "cookie")]["required"] is False
    assert params[("search", "query")]["required"] is False
    assert params[("x-limit", "header")]["schema"]["type"] == "integer"


# -- 5. Problem details --------------------------------------------------------

@dataclass
class Item:
    name: str
    qty: int


def test_problem_details_default_and_opt_out() -> None:
    app = darter.App()

    @app.post("/items")
    async def create(item: Item):
        return {"name": item.name}

    @app.get("/teapot")
    async def teapot():
        raise darter.HTTPError("short and stout", status=418,
                               problem_type="https://example.com/teapot",
                               extensions={"trace": "abc"})

    @app.get("/crash")
    async def crash():
        raise RuntimeError("kaboom")

    with TestClient(app) as client:
        not_found = client.get("/missing")
        assert not_found.status_code == 404
        assert not_found.headers["content-type"] == \
            "application/problem+json"
        body = not_found.json()
        assert body["type"] == "about:blank"
        assert body["title"] == "Not Found"
        assert body["status"] == 404
        assert body["instance"] == "/missing"
        assert body["error"] == body["detail"]  # legacy compat field

        method = client.request("DELETE", "/items")
        assert method.status_code == 405
        assert method.json()["title"] == "Method Not Allowed"
        assert "POST" in method.headers["allow"]

        invalid = client.post("/items", json={"name": "x"})
        assert invalid.status_code == 422
        assert invalid.json()["errors"]
        assert invalid.json()["title"] == "Unprocessable Entity"

        custom = client.get("/teapot")
        assert custom.json()["type"] == "https://example.com/teapot"
        assert custom.json()["trace"] == "abc"

        crash_resp = client.get("/crash")
        assert crash_resp.status_code == 500
        assert crash_resp.json()["detail"] == "Internal Server Error"
        assert "kaboom" not in crash_resp.text

    legacy = darter.App(problem_details=False)

    @legacy.get("/x")
    async def x():
        raise darter.NotFound("gone")

    with TestClient(legacy) as client:
        resp = client.get("/x")
        assert resp.status_code == 404
        assert resp.headers["content-type"] == "application/json"
        assert resp.json() == {"error": "gone"}
        assert client.get("/missing").json() == {"error": "Not Found"}


# -- 7. Health / readiness ------------------------------------------------------

def test_healthz_and_readyz() -> None:
    state = {"db": True}
    app = darter.App()
    app.health_route()
    app.add_readiness_check("db", lambda: state["db"])

    async def cache_check():
        return True

    app.add_readiness_check("cache", cache_check)

    def broken():
        raise RuntimeError("down")

    app.add_readiness_check("broken", broken)

    @app.get("/x")
    async def x():
        return {}

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        ready = client.get("/readyz")
        assert ready.status_code == 503  # broken check
        assert ready.json()["checks"]["db"] == "ok"
        assert "down" in ready.json()["checks"]["broken"]
        # Liveness unaffected by readiness.
        assert client.get("/healthz").status_code == 200

    app2 = darter.App()
    app2.add_readiness_check("db", lambda: state["db"])

    with TestClient(app2) as client:
        assert client.get("/readyz").status_code == 200
        state["db"] = False
        # Not cached: flips immediately.
        assert client.get("/readyz").status_code == 503
        state["db"] = True
        assert client.get("/readyz").status_code == 200


# -- 8. Timeouts + body limits ---------------------------------------------------

def test_handler_timeout_504_and_worker_survives() -> None:
    app = darter.App()

    @app.get("/slow", timeout=0.1)
    async def slow():
        await asyncio.sleep(5)
        return {"done": True}

    @app.get("/sync-slow", timeout=0.1)
    def sync_slow():
        time.sleep(1)
        return {"done": True}

    @app.get("/fast")
    async def fast():
        return {"ok": True}

    with TestClient(app) as client:
        resp = client.get("/slow")
        assert resp.status_code == 504
        assert resp.json()["title"] == "Gateway Timeout"
        assert resp.headers["content-type"] == "application/problem+json"
        assert client.get("/sync-slow").status_code == 504
        assert client.get("/fast").json() == {"ok": True}


def test_app_level_timeout_and_di_teardown_on_timeout() -> None:
    events: list[str] = []

    def dep():
        yield 1
        events.append("teardown")

    app = darter.App(request_timeout=0.1)

    @app.get("/slow")
    async def slow(value=Depends(dep)):  # noqa: B008
        await asyncio.sleep(5)
        return {}

    with TestClient(app) as client:
        assert client.get("/slow").status_code == 504
    assert events == ["teardown"]


def test_body_limits_global_route_and_streaming() -> None:
    app = darter.App(max_body=16)

    @app.post("/small")
    async def small(request):
        return {"size": len(request.body)}

    @app.post("/big", max_body="1KB")
    async def big(request):
        return {"size": len(request.body)}

    @app.post("/tiny", max_body=4)
    async def tiny(request):
        return {"size": len(request.body)}

    @app.post("/stream", stream_body=True, max_body=8)
    async def stream(request):
        total = 0
        async for chunk in request.body_stream():
            total += len(chunk)
        return {"size": total}

    with TestClient(app) as client:
        assert client.post("/small", body=b"x" * 16).status_code == 200
        too_big = client.post("/small", body=b"x" * 17)
        assert too_big.status_code == 413
        assert too_big.json()["title"] == "Payload Too Large"
        # Route cap raises above the global cap.
        assert client.post("/big", body=b"x" * 100).status_code == 200
        assert client.post("/big", body=b"x" * 2000).status_code == 413
        # Route cap below the global cap.
        assert client.post("/tiny", body=b"x" * 5).status_code == 413
        # Streaming: Content-Length precheck.
        assert client.post("/stream", body=b"x" * 9).status_code == 413
        assert client.post("/stream", body=b"x" * 8).json() == {"size": 8}
        port = client.port
        assert port is not None
        # Streaming chunked: counted as it arrives.
        status = asyncio.run(_chunked_post(port, "/stream", b"x" * 20))
        assert status == 413
        status = asyncio.run(_chunked_post(port, "/stream", b"x" * 4))
        assert status == 200


async def _chunked_post(port: int, path: str, body: bytes) -> int:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"POST {path} HTTP/1.1\r\nhost: test\r\nconnection: close\r\n"
        "transfer-encoding: chunked\r\n\r\n".encode()
        + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(-1), timeout=10)
    writer.close()
    return int(raw.split(b" ")[1])


# -- 6. Graceful shutdown ---------------------------------------------------------

async def test_shutdown_drains_inflight_and_closes_ws() -> None:
    app = darter.App(shutdown_timeout=5)
    started = asyncio.Event()

    @app.get("/slow")
    async def slow():
        started.set()
        await asyncio.sleep(0.4)
        return {"done": True}

    @app.websocket("/ws")
    async def ws_handler(request, ws):
        await ws.send("hi")
        await ws.receive()

    async with AsyncTestClient(app) as client:
        ws = await client.websocket("/ws")
        assert await ws.recv_text() == "hi"
        slow_task = asyncio.ensure_future(client.request("GET", "/slow"))
        await asyncio.wait_for(started.wait(), timeout=5)
        shutdown_task = asyncio.ensure_future(app.shutdown())
        # In-flight request completes despite shutdown.
        response = await asyncio.wait_for(slow_task, timeout=5)
        assert response.status == 200
        assert response.json() == {"done": True}
        # Websocket got a clean 1001 close.
        opcode, payload = await asyncio.wait_for(ws.recv(), timeout=5)
        assert opcode == 0x8
        assert int.from_bytes(payload[:2], "big") == 1001
        await asyncio.wait_for(shutdown_task, timeout=5)
        assert app._shutting_down is True
        ready = await app._readyz_handler(
            darter.Request("GET", "/readyz", "HTTP/1.1",
                           darter.http.Headers()))
        assert ready.status == 503


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_graceful_shutdown_subprocess_sigterm(tmp_path) -> None:
    marker = tmp_path / "marker.txt"
    port = _free_port()
    script = tmp_path / "app_main.py"
    script.write_text(f"""
import asyncio
import darter

app = darter.App(shutdown_timeout=5)
app.health_route()

class Svc:
    pass

def make_svc():
    yield Svc()
    with open({str(marker)!r}, "a") as fh:
        fh.write("teardown\\n")

app.provide(Svc, make_svc, scope="app")

@app.get("/slow")
async def slow(svc: Svc):
    await asyncio.sleep(0.6)
    return {{"done": True}}

@app.on_shutdown
def hook():
    with open({str(marker)!r}, "a") as fh:
        fh.write("hook\\n")

app.run("127.0.0.1", {port})
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 15
        while True:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/healthz",
                        timeout=2) as resp:
                    assert resp.status == 200
                    break
            except Exception:  # noqa: BLE001 - server not up yet
                if time.time() > deadline:
                    raise AssertionError(
                        f"server did not start: {proc.poll()}")
                time.sleep(0.1)

        result: dict = {}

        def slow_request() -> None:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/slow", timeout=10) as resp:
                result["status"] = resp.status
                result["body"] = json.loads(resp.read())

        thread = threading.Thread(target=slow_request)
        thread.start()
        time.sleep(0.2)  # request is in flight
        proc.send_signal(signal.SIGTERM)
        thread.join(timeout=10)
        assert result == {"status": 200, "body": {"done": True}}
        assert proc.wait(timeout=15) == 0
        # Listener is gone.
        with socket.socket() as sock:
            sock.settimeout(2)
            assert sock.connect_ex(("127.0.0.1", port)) != 0
        assert marker.read_text().splitlines() == ["hook", "teardown"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_di_lazy_transient_and_stream_teardown() -> None:
    events: list[str] = []

    class Svc:
        pass

    def make_svc():
        events.append("svc-in")
        yield Svc()
        events.append("svc-out")

    app = darter.App()
    app.provide(Svc, make_svc, scope="transient")

    @app.get("/lazy")
    async def lazy(svc=darter.DI(Svc, lazy=True)):  # noqa: B008
        events.append("handler")
        resolved = await svc
        return {"ok": isinstance(resolved, Svc)}

    @app.get("/stream")
    async def stream(svc: Svc):
        async def gen():
            yield b"one"
            events.append("streaming")
            yield b"two"

        return darter.Response.stream(gen())

    with TestClient(app) as client:
        assert client.get("/lazy").json() == {"ok": True}
        assert events == ["handler", "svc-in", "svc-out"]
        events.clear()
        assert client.get("/stream").content == b"onetwo"
        # Teardown after the stream is exhausted, not before.
        assert events == ["svc-in", "streaming", "svc-out"]


def test_cors_origin_regex_and_query_marker_required() -> None:
    app = darter.App(cors={"origins": [],
                           "origin_regex": r"https://.*\.example\.com"})

    @app.get("/x")
    async def x(q: Annotated[str, Query()]):
        return {"q": q}

    with TestClient(app) as client:
        ok = client.get("/x?q=1",
                        headers={"origin": "https://a.example.com"})
        assert ok.headers["access-control-allow-origin"] == \
            "https://a.example.com"
        denied = client.get("/x?q=1",
                            headers={"origin": "https://example.com.evil.io"})
        assert "access-control-allow-origin" not in denied.headers
        missing = client.get("/x")
        assert missing.status_code == 422
        assert missing.json()["errors"][0]["loc"] == ["query", "q"]


async def test_ws_security_rejected_pre_upgrade() -> None:
    app = darter.App()
    app.add_security_scheme(
        "api_key", darter.api_key(verify=lambda k: k == "s3cret"))

    @app.websocket("/ws", security="api_key")
    async def ws_handler(request, ws):
        await ws.send("hi")

    async with AsyncTestClient(app) as client:
        with pytest.raises(RuntimeError, match="401"):
            await client.websocket("/ws")


def test_python_workers_sigterm_drain(tmp_path) -> None:
    # Force the Python engine even when the Rust wheel is installed.
    port = _free_port()
    script = tmp_path / "py_workers.py"
    script.write_text(f"""
import sys
sys.modules["darter._core"] = None
import asyncio
import darter

app = darter.App(shutdown_timeout=5)
app.health_route()

@app.get("/slow")
async def slow():
    await asyncio.sleep(0.6)
    return {{"done": True}}

app.run("127.0.0.1", {port}, workers=2)
""")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 15
        while True:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/healthz",
                        timeout=2) as resp:
                    assert resp.status == 200
                    break
            except Exception:  # noqa: BLE001 - server not up yet
                if time.time() > deadline:
                    raise AssertionError("workers did not start")
                time.sleep(0.1)
        result: dict = {}

        def slow_request() -> None:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/slow", timeout=10) as resp:
                result["status"] = resp.status

        thread = threading.Thread(target=slow_request)
        thread.start()
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        thread.join(timeout=10)
        assert result == {"status": 200}
        assert proc.wait(timeout=20) == 0
        with socket.socket() as sock:
            sock.settimeout(2)
            assert sock.connect_ex(("127.0.0.1", port)) != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_prefix_mounts_everything() -> None:
    app = darter.App(prefix="/custom/")  # trailing slash normalized
    assert app.prefix == "/custom"
    app.health_route()
    app.add_readiness_check("db", lambda: True)
    app.static_route("/version", {"version": "1"})

    @app.get("/")
    async def root():
        return {"root": True}

    @app.get("/users/{user_id}")
    async def user(user_id: int):
        return {"user_id": user_id}

    with TestClient(app) as client:
        assert client.get("/custom/users/42").json() == {"user_id": 42}
        assert client.get("/custom/").json() == {"root": True}
        assert client.get("/custom").json() == {"root": True}
        assert client.get("/custom/healthz").json() == {"status": "ok"}
        assert client.get("/custom/readyz").status_code == 200
        assert client.get("/custom/version").json() == {"version": "1"}
        # Unprefixed paths do not exist.
        for path in ("/users/42", "/healthz", "/readyz", "/openapi.json",
                     "/docs", "/redoc", "/"):
            assert client.get(path).status_code == 404, path
        schema = client.get("/custom/openapi.json").json()
        assert schema["servers"] == [{"url": "/custom"}]
        assert "/users/{user_id}" in schema["paths"]
        assert "/healthz" in schema["paths"]
        assert not any(path.startswith("/custom")
                       for path in schema["paths"])
        docs = client.get("/custom/docs")
        assert docs.status_code == 200
        assert "/custom/openapi.json" in docs.text  # prefixed fetch
        redoc = client.get("/custom/redoc")
        assert "/custom/openapi.json" in redoc.text


def test_prefix_alias_and_validation() -> None:
    assert darter.App(root_path="/api").prefix == "/api"
    assert darter.App().prefix == ""
    assert darter.App(prefix="/").prefix == ""
    with pytest.raises(ValueError):
        darter.App(prefix="custom")
    with pytest.raises(ValueError):
        darter.App(prefix="/a", root_path="/b")
    # Default unchanged: no servers entry, paths as registered.
    app = darter.App()

    @app.get("/x")
    async def x():
        return {}

    schema = app.openapi_schema()
    assert "servers" not in schema
    assert "/x" in schema["paths"]
