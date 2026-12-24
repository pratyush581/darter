"""Phase 4B parity on the Rust engine: a real subprocess running
app.run() (Rust core when the wheel is built), exercised over sockets,
then SIGTERM-drained. Skipped when darter._core is not importable."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

import darter

pytestmark = pytest.mark.skipif(
    not darter.App().has_rust_core(),
    reason="Rust core (darter._core) not built")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port: int, method: str, path: str, *, headers=None,
             body: bytes | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method, data=body,
        headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, \
                resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, \
            exc.read()


def _wait_ready(port: int, proc: subprocess.Popen) -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise AssertionError(f"server exited early: {out}")
        try:
            status, _, _ = _request(port, "GET", "/healthz")
            if status == 200:
                return
        except Exception:  # noqa: BLE001,S110 - not up yet
            pass
        time.sleep(0.1)
    raise AssertionError("server did not start")


APP_SCRIPT = """
import asyncio
from typing import Annotated
import darter
from darter import Depends, Header

app = darter.App(max_body=16, shutdown_timeout=5)
app.add_cors(origins=["https://example.com"], credentials=True)
app.health_route()
app.add_readiness_check("db", lambda: True)
app.add_security_scheme(
    "api_key", darter.api_key(verify=lambda k: k == "s3cret"))

events = []

def dep():
    events.append("in")
    yield "dep"
    events.append("out")

@app.get("/items", security="api_key")
async def items(x_token: Annotated[str, Header()], value=Depends(dep)):
    return {"token": x_token, "value": value, "events": list(events)}

@app.get("/events")
async def get_events():
    return {"events": list(events)}

@app.post("/big", max_body="1KB")
async def big(request):
    return {"size": len(request.body)}

@app.post("/tiny", max_body=4)
async def tiny(request):
    return {"size": len(request.body)}

@app.get("/slow", timeout=0.2)
async def slow():
    await asyncio.sleep(5)
    return {}

@app.get("/drain")
async def drain():
    await asyncio.sleep(0.6)
    return {"done": True}

@app.on_shutdown
def hook():
    with open(MARKER, "a") as fh:
        fh.write("hook\\n")

app.run("127.0.0.1", PORT, workers=WORKERS)
"""


def _start(tmp_path, workers: int = 1):
    marker = tmp_path / "marker.txt"
    port = _free_port()
    script = tmp_path / "rust_app.py"
    script.write_text(
        f"MARKER = {str(marker)!r}\nPORT = {port}\nWORKERS = {workers}\n"
        + APP_SCRIPT)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    proc = subprocess.Popen(
        [sys.executable, str(script)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    _wait_ready(port, proc)
    return proc, port, marker


def test_rust_parity_battle_features(tmp_path) -> None:
    proc, port, marker = _start(tmp_path)
    try:
        # CORS preflight (framework OPTIONS route, not core auto-OPTIONS)
        status, headers, _ = _request(port, "OPTIONS", "/items", headers={
            "origin": "https://example.com",
            "access-control-request-method": "GET",
            "access-control-request-headers": "x-token"})
        assert status == 204
        assert headers["access-control-allow-origin"] == \
            "https://example.com"
        assert "Origin" in headers["vary"]

        # Security + header injection + DI
        status, headers, body = _request(port, "GET", "/items", headers={
            "origin": "https://example.com"})
        assert status == 401
        assert headers["content-type"] == "application/problem+json"
        assert headers["access-control-allow-origin"] == \
            "https://example.com"
        status, _, body = _request(port, "GET", "/items", headers={
            "x-api-key": "s3cret"})
        assert status == 422  # missing x-token
        assert json.loads(body)["errors"][0]["loc"] == ["header", "x-token"]
        status, _, body = _request(port, "GET", "/items", headers={
            "x-api-key": "s3cret", "x-token": "abc"})
        assert status == 200
        assert json.loads(body)["token"] == "abc"
        # DI teardown ran after the response.
        status, _, body = _request(port, "GET", "/events")
        assert json.loads(body)["events"] == ["in", "out"]

        # Core-generated problem details: 404 / 405 / 413
        status, headers, body = _request(port, "GET", "/missing")
        assert status == 404
        assert headers["content-type"] == "application/problem+json"
        assert json.loads(body)["instance"] == "/missing"
        status, headers, body = _request(port, "DELETE", "/items")
        assert status == 405
        assert json.loads(body)["title"] == "Method Not Allowed"
        status, _, body = _request(port, "POST", "/big", body=b"x" * 2000)
        assert status == 413
        assert json.loads(body)["title"] == "Payload Too Large"

        # Body limits: route raises above global, route below global.
        status, _, _ = _request(port, "POST", "/big", body=b"x" * 100)
        assert status == 200
        status, _, _ = _request(port, "POST", "/tiny", body=b"x" * 5)
        assert status == 413

        # Readiness + timeout
        status, _, body = _request(port, "GET", "/readyz")
        assert status == 200
        assert json.loads(body)["checks"] == {"db": "ok"}
        status, _, body = _request(port, "GET", "/slow")
        assert status == 504
        assert json.loads(body)["title"] == "Gateway Timeout"

        # SIGTERM drains the in-flight request, then exits 0.
        result: dict = {}

        def drain_request() -> None:
            status, _, body = _request(port, "GET", "/drain")
            result["status"] = status
            result["body"] = json.loads(body)

        thread = threading.Thread(target=drain_request)
        thread.start()
        time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        thread.join(timeout=10)
        assert result == {"status": 200, "body": {"done": True}}
        assert proc.wait(timeout=15) == 0
        assert marker.read_text().splitlines() == ["hook"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_rust_workers_sigterm_drain(tmp_path) -> None:
    proc, port, marker = _start(tmp_path, workers=2)
    try:
        status, _, _ = _request(port, "GET", "/readyz")
        assert status == 200
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0
        with socket.socket() as sock:
            sock.settimeout(2)
            assert sock.connect_ex(("127.0.0.1", port)) != 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_rust_prefix_mount(tmp_path) -> None:
    port = _free_port()
    script = tmp_path / "rust_prefix.py"
    script.write_text(f"""
import darter

app = darter.App(prefix="/custom")
app.health_route()

@app.get("/users/{{user_id}}")
async def user(user_id: int):
    return {{"user_id": user_id}}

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
                status, _, _ = _request(port, "GET", "/custom/healthz")
                if status == 200:
                    break
            except Exception:  # noqa: BLE001,S110 - not up yet
                pass
            if time.time() > deadline:
                raise AssertionError("prefixed server did not start")
            time.sleep(0.1)
        status, _, body = _request(port, "GET", "/custom/users/42")
        assert status == 200
        assert json.loads(body) == {"user_id": 42}
        assert _request(port, "GET", "/users/42")[0] == 404
        assert _request(port, "GET", "/healthz")[0] == 404
        status, _, body = _request(port, "GET", "/custom/openapi.json")
        assert status == 200
        schema = json.loads(body)
        assert schema["servers"] == [{"url": "/custom"}]
        assert "/users/{user_id}" in schema["paths"]
        status, _, body = _request(port, "GET", "/custom/docs")
        assert status == 200
        assert b"/custom/openapi.json" in body
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
