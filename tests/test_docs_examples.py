"""Documentation snippets, executed.

Every key example in README.md / docs/ appears here as a real app driven
over real sockets (Python engine). If a doc snippet breaks, this fails.
"""

from __future__ import annotations

from dataclasses import dataclass

import darter
from darter.runtime import CircuitBreaker, retry
from tests.conftest import TestClient


async def test_readme_hello_world() -> None:
    app = darter.App()
    app.health_route()

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/users/42?limit=5")
        assert resp.status == 200
        assert resp.json() == {"user_id": 42, "limit": 5}
        resp = await client.request("GET", "/healthz")
        assert resp.json() == {"status": "ok"}


async def test_index_echo() -> None:
    app = darter.App()

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    async with TestClient(app) as client:
        resp = await client.request("POST", "/echo", json_body={"hi": 1})
        assert resp.json() == {"got": {"hi": 1}}


async def test_di_and_override() -> None:
    class Database:
        name = "real"

    app = darter.App()
    app.provide(Database, Database, scope="app")

    @app.get("/db")
    async def db_info(db: Database = darter.DI(Database)):  # noqa: B008 - DI marker is the API
        return {"name": db.name}

    async with TestClient(app) as client:
        assert (await client.request("GET", "/db")).json() == {"name": "real"}
        app.override(Database, lambda: type("Fake", (), {"name": "fake"})())
        assert (await client.request("GET", "/db")).json() == {"name": "fake"}
        app.providers.reset_overrides()


async def test_config_env_override(monkeypatch) -> None:
    monkeypatch.setenv("DARTER_DB__URL", "postgres://override")
    app = darter.App(config={"db": {"url": "postgres://file"}})
    assert app.config.db.url == "postgres://override"


async def test_middleware_and_error() -> None:
    class DomainError(Exception):
        pass

    app = darter.App()

    @app.middleware
    async def add_header(request, next_call):
        response = await next_call()
        if not isinstance(response, darter.Response):
            response = darter.Response.json(response)
        response.headers.append(("x-frame-options", "DENY"))
        return response

    @app.error(DomainError)
    async def handle_domain(exc: DomainError):
        return 418, {"domain": str(exc)}

    @app.get("/ok")
    async def ok():
        return {"ok": True}

    @app.get("/boom")
    async def boom():
        raise DomainError("nope")

    async with TestClient(app) as client:
        resp = await client.request("GET", "/ok")
        assert resp.headers.get("x-frame-options") == "DENY"
        resp = await client.request("GET", "/boom")
        assert resp.status == 418
        assert resp.json() == {"domain": "nope"}


async def test_static_routes() -> None:
    app = darter.App()
    app.static_route("/plain", "hello", headers={"x-test": "1"})

    @app.static("/version")
    def version():
        return {"version": "1.2.3"}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/plain")
        assert resp.text() == "hello"
        assert resp.headers.get("x-test") == "1"
        assert (await client.request("GET", "/version")).json() == {
            "version": "1.2.3"}


async def test_sse_events() -> None:
    app = darter.App()

    @app.sse("/events", keepalive=15)
    async def events(request):
        yield darter.SSEEvent(data="one", event="token", id="1")
        yield {"data": "two"}

    async with TestClient(app) as client:
        resp = await client.request("GET", "/events")
        assert resp.status == 200
        assert "event: token" in resp.text()
        assert "data: one" in resp.text()


async def test_websocket_echo_close_tuple() -> None:
    app = darter.App()

    @app.websocket("/ws/{session_id}")
    async def socket(request, ws):
        await ws.accept()
        ws.join(f"chat:{request.path_params['session_id']}")
        while True:
            msg = await ws.receive()
            if msg[0] == "close":  # ("close", code, reason) — 3-tuple
                break
            kind, data = msg
            if kind == "text":
                await ws.send_json({"echo": data})

    async with TestClient(app) as client:
        ws = await client.websocket("/ws/demo")
        await ws.send_text("hi")
        assert '"echo":"hi"' in await ws.recv_text()
        await ws.close()


async def test_send_file_range(tmp_path) -> None:
    target = tmp_path / "data.txt"
    target.write_bytes(b"0123456789")
    app = darter.App()

    @app.get("/files/{name}")
    async def download(request, name: str):
        return await darter.send_file(
            request, str(tmp_path / name), filename=name, download=True)

    async with TestClient(app) as client:
        resp = await client.request(
            "GET", "/files/data.txt", headers={"range": "bytes=5-9"})
        assert resp.status == 206
        assert resp.body == b"56789"


async def test_retry_and_breaker() -> None:
    attempts = {"n": 0}

    async def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("boom")
        return "ok"

    assert await retry(flaky, retries=5, backoff=0.001) == "ok"

    breaker = CircuitBreaker(failure_threshold=2, reset_timeout=60.0)

    async def always_fail():
        raise RuntimeError("down")

    for _ in range(2):
        try:
            await breaker.call(always_fail)
        except RuntimeError:
            pass
    assert breaker.state == "open"


@dataclass
class _DocsItem:
    """Module-level on purpose: body-model detection needs a resolvable
    annotation (a class local to a test under future-annotations is a
    string the framework cannot resolve to a model)."""

    name: str
    price: float


# -- Phase 4 docs: logging / OpenAPI / testing / Depends+validation --------
# Snippets below mirror docs/tutorial/{logging,openapi,testing,
# depends-validation}.md and the README TestClient example, executed
# against the API on main. Phase-4-only APIs (add_cors, Header/Cookie,
# problem details, readiness, prefix, env config, DI teardown/nesting)
# are syntax-checked in the docs and re-verified by the parent against
# the merged battle branch; they are intentionally not executed here.


def test_readme_testclient_snippet() -> None:
    from darter.testing import TestClient as SyncClient

    app = darter.App()
    app.health_route()

    @app.get("/users/{user_id}")
    async def get_user(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    with SyncClient(app) as client:
        assert client.get("/users/42", params={"limit": 5}).json() == {
            "user_id": 42, "limit": 5}
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert "status" in resp.text  # property, not a method


def test_logging_tutorial_snippets() -> None:
    import asyncio

    from darter.logs import format_record, get_logger
    from darter.testing import TestClient as SyncClient

    records: list[dict] = []
    app = darter.App(docs=False, log_sink=records.append, log_level="debug")
    app.logger.info("example_ready", hint="try /ws/demo")
    assert records[0]["event"] == "example_ready"

    # logger.context scoping (tutorial: bind_context and logger.context)
    with app.logger.context(user_id=42):
        app.logger.info("charged", amount=9)
    app.logger.info("after")
    charged = next(r for r in records if r["event"] == "charged")
    assert charged["user_id"] == 42 and charged["amount"] == 9
    assert "user_id" not in records[-1]

    # JSON vs pretty formatting
    assert '"event": "charged"' in format_record(charged, "json")
    assert "INFO" in format_record(charged, "pretty")

    # bind_context + spawn propagation + auto request_id
    @app.get("/who/{name}")
    async def who(name: str):
        app.logger.bind_context(user=name)

        async def background():
            app.logger.info("background")

        app.spawn(background())
        await asyncio.sleep(0.05)
        app.logger.info("handler")
        return {"name": name}

    with SyncClient(app) as client:
        assert client.get("/who/alice").json() == {"name": "alice"}
    handler_rec = next(r for r in records if r["event"] == "handler")
    bg_rec = next(r for r in records if r["event"] == "background")
    assert handler_rec["user"] == bg_rec["user"] == "alice"
    assert handler_rec["request_id"] == bg_rec["request_id"]
    assert handler_rec["path"] == "/who/alice"

    # per-module levels + stdlib bridge (idempotent get_logger)
    app.logger.set_level("warning", module="my.module")
    stdlib_log = get_logger("darter.docs_test")
    assert get_logger("darter.docs_test") is stdlib_log


def test_openapi_tutorial_snippet() -> None:
    from darter.testing import TestClient as SyncClient

    app = darter.App(title="Billing API", version="1.2.0",
                     description="Charges, refunds, receipts.")
    app.health_route()

    @app.get("/users/{user_id}", tags=["users"], summary="Fetch one user")
    async def get_user(user_id: int, limit: int = 10) -> dict:
        """Fetch a user by id.

        Longer description text becomes the operation description.
        """
        return {"user_id": user_id, "limit": limit}

    schema = app.openapi_schema()
    assert schema["openapi"] == "3.1.0"
    assert schema["info"] == {"title": "Billing API", "version": "1.2.0",
                               "description": "Charges, refunds, receipts."}
    op = schema["paths"]["/users/{user_id}"]["get"]
    assert op["summary"] == "Fetch one user"
    assert op["tags"] == ["users"]
    assert "Longer description" in op["description"]

    with SyncClient(app) as client:
        assert client.get("/openapi.json").status_code == 200
        docs = client.get("/docs")
        assert docs.status_code == 200
        assert "swagger" in docs.text.lower()
        assert client.get("/redoc").status_code == 200

    # docs=False disables schema + both UIs
    quiet = darter.App(docs=False)

    @quiet.get("/x")
    async def x():
        return {"ok": True}

    with SyncClient(quiet) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


def test_depends_and_validation_tutorial_snippets() -> None:
    from darter.testing import TestClient as SyncClient

    app = darter.App(docs=False)

    def get_db():
        return {"db": "connected"}

    @app.get("/db")
    async def db_info(db=darter.Depends(get_db),  # noqa: B008
                      db2=darter.Depends(get_db)):  # noqa: B008
        return {"same": db is db2}

    @app.post("/items", status_code=201)  # OpenAPI metadata only
    async def create(body: _DocsItem):
        return 201, {"name": body.name, "price": body.price}

    with SyncClient(app) as client:
        # Depends factory cached within the request
        assert client.get("/db").json() == {"same": True}
        # Body-model validation: ok / invalid / missing
        ok = client.post("/items", json={"name": "x", "price": 2})
        assert ok.status_code == 201
        assert ok.json() == {"name": "x", "price": 2.0}
        assert client.post(
            "/items", json={"price": "no"}).status_code == 422
        assert client.post("/items", json={}).status_code == 422
        assert client.post("/items").status_code == 422


# -- Docs clarity audit: how-do-I examples executed against main -----------
# Mirrors the new/expanded tutorial examples whose API exists on main:
# uploads (buffered parts, 413/415, streaming guard + progress), background
# (spawn/schedule/retry-filter/breaker recovery/run_blocking), websocket
# pause/unpause + rooms + resume replay, SSE Last-Event-ID resume, DI
# scopes, config deep-merge override. Phase-4-only snippets (ws.gate,
# env-wise config files, Depends teardown/nesting, Header/Cookie, CORS/
# security schemes/prefix) are syntax-checked in the docs and marked
# Phase 4 there; they are intentionally not executed here.


def _multipart(boundary: str, filename: str, content_type: str,
               data: bytes) -> bytes:
    return (
        f"--{boundary}\r\n"
        f'content-disposition: form-data; name="note"\r\n\r\nhello\r\n'
        f"--{boundary}\r\n"
        f'content-disposition: form-data; name="file"; '
        f'filename="{filename}"\r\n'
        f"content-type: {content_type}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()


async def test_uploads_tutorial_buffered_parts_and_errors() -> None:
    app = darter.App(docs=False)

    @app.post("/upload", max_size="1KB", types=["image/*", ".pdf"])
    async def upload(request):
        saved = []
        for part in request.parts():
            if part.filename is None:
                continue
            saved.append({"field": part.name, "filename": part.filename,
                          "content_type": part.content_type,
                          "bytes": len(part.data)})
        return {"files": saved}

    headers = {"content-type": "multipart/form-data; boundary=B"}
    async with TestClient(app) as client:
        ok = await client.request(
            "POST", "/upload", headers=headers,
            body=_multipart("B", "photo.png", "image/png", b"PNGDATA"))
        assert ok.status == 200
        assert ok.json() == {"files": [{"field": "file",
                                        "filename": "photo.png",
                                        "content_type": "image/png",
                                        "bytes": 7}]}
        # wrong type -> 415, handler never runs
        bad_type = await client.request(
            "POST", "/upload", headers=headers,
            body=_multipart("B", "x.exe", "application/x-msdownload", b"MZ"))
        assert bad_type.status == 415
        # over max_size -> 413
        too_big = await client.request(
            "POST", "/upload", headers=headers,
            body=_multipart("B", "photo.png", "image/png", b"x" * 2048))
        assert too_big.status == 413
        # types set but not multipart -> 415; missing boundary -> 400
        not_mp = await client.request(
            "POST", "/upload", headers={"content-type": "text/plain"},
            body=b"hi")
        assert not_mp.status == 415
        no_boundary = await client.request(
            "POST", "/upload",
            headers={"content-type": "multipart/form-data"}, body=b"hi")
        assert no_boundary.status == 400


async def test_uploads_tutorial_streaming_guard_and_progress(tmp_path) -> None:
    from pathlib import Path

    from darter.files import MultipartParser, UploadGuard

    progress: dict[str, int] = {}
    app = darter.App(docs=False)

    @app.post("/upload/{upload_id}", stream_body=True)
    async def upload(request, upload_id: str):
        boundary = (request.content_type or "").split(
            "boundary=")[-1].strip().strip('"')
        guard = UploadGuard(darter.parse_size("1KB"), ["video/*", ".mp4"])
        handle = None
        files: list[str] = []

        def on_part(name, filename, content_type):
            nonlocal handle
            if filename is None:
                return
            guard.check_part_start(name, filename, content_type)
            safe = Path(filename).name
            handle = open(tmp_path / safe, "wb")
            files.append(safe)

        def on_data(data):
            guard.check_bytes(len(data))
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
            parser.finish()
        finally:
            on_end()
        return {"stored": files, "bytes": guard.total}

    @app.get("/upload/{upload_id}/progress")
    async def upload_progress(upload_id: str):
        return {"bytes_received": progress.get(upload_id, 0)}

    headers = {"content-type": "multipart/form-data; boundary=B"}
    async with TestClient(app) as client:
        ok = await client.request(
            "POST", "/upload/u1", headers=headers,
            body=_multipart("B", "../clip.mp4", "video/mp4", b"VIDEODATA"))
        assert ok.status == 200
        assert ok.json()["stored"] == ["clip.mp4"]  # ../ stripped
        assert (tmp_path / "clip.mp4").read_bytes() == b"VIDEODATA"
        prog = await client.request("GET", "/upload/u1/progress")
        assert prog.json()["bytes_received"] > 0
        # guard trips mid-stream: wrong type 415, oversize 413
        bad = await client.request(
            "POST", "/upload/u2", headers=headers,
            body=_multipart("B", "x.exe", "application/x-msdownload", b"MZ"))
        assert bad.status == 415
        big = await client.request(
            "POST", "/upload/u3", headers=headers,
            body=_multipart("B", "clip.mp4", "video/mp4", b"x" * 4096))
        assert big.status == 413


async def test_background_tutorial_spawn_schedule_retry_breaker() -> None:
    import asyncio

    from darter.runtime import run_blocking

    app = darter.App(docs=False)
    effects: list[str] = []

    async def send_email(user_id: int) -> None:
        effects.append(f"email:{user_id}")

    @app.post("/signup")
    async def signup(request):
        app.spawn(send_email(7))       # coroutine object; reply won't wait
        return 201, {"id": 7}

    runs: list[int] = []

    @app.schedule(0.05)
    async def cleanup() -> None:
        runs.append(1)

    async with TestClient(app) as client:
        resp = await client.request("POST", "/signup", json_body={})
        assert resp.status == 201
        for _ in range(50):
            if effects and runs:
                break
            await asyncio.sleep(0.02)
    assert effects == ["email:7"]
    assert runs  # scheduled job ran (first run after the interval)

    # retry only listed exceptions; others fail immediately
    attempts = {"n": 0}

    async def bad_request() -> None:
        attempts["n"] += 1
        raise ValueError("nope")

    try:
        await retry(bad_request, retries=5, backoff=0.001,
                    exceptions=(ConnectionError,))
    except ValueError:
        pass
    assert attempts["n"] == 1

    # breaker: open -> fail fast 503 -> half-open -> success closes
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=0.05)

    async def down() -> None:
        raise RuntimeError("down")

    try:
        await breaker.call(down)
    except RuntimeError:
        pass
    assert breaker.state == "open"
    try:
        await breaker.call(down)
        raise AssertionError("open breaker must fail fast")
    except darter.ServiceUnavailable:
        pass
    await asyncio.sleep(0.06)

    async def up() -> str:
        return "ok"

    assert await breaker.call(up) == "ok"
    assert breaker.state == "closed"

    assert await run_blocking(lambda x: x * 2, 21) == 42


async def test_websocket_tutorial_pause_rooms_resume() -> None:
    import asyncio

    app = darter.App(docs=False)
    app.sessions.append("s1", "token", "one")
    app.sessions.append("s1", "token", "two")
    app.sessions.append("s1", "token", "three")

    @app.websocket("/ws/{session_id}")
    async def socket(request, ws):
        sid = request.path_params["session_id"]
        ws.join(f"chat:{sid}")
        for e in app.sessions.events(
                sid, after_seq=int(request.query.get("after", "0"))):
            await ws.send_json(e.as_dict())
        while True:
            msg = await ws.receive()
            if msg[0] == "close":
                break
            kind, data = msg
            if kind != "text":
                continue
            if data == "pause-me":
                ws.pause()             # reads stop; sends keep flowing

                async def notice_then_unpause() -> None:
                    await asyncio.sleep(0.1)
                    await ws.send_json({"notice": "while-paused"})
                    ws.unpause()       # backlog arrives, in order

                app.spawn(notice_then_unpause())
            else:
                await app.broadcast(f"chat:{sid}", f"chat: {data}")

    async with TestClient(app) as client:
        # resume: after=1 replays seq 2 and 3 only
        ws1 = await client.websocket("/ws/s1?after=1")
        assert '"seq":2' in await ws1.recv_text()
        assert '"seq":3' in await ws1.recv_text()
        # rooms: broadcast reaches every member, sender included
        ws2 = await client.websocket("/ws/s1?after=3")
        await ws1.send_text("hello")
        assert "chat: hello" in await ws1.recv_text()
        assert "chat: hello" in await ws2.recv_text()
        # pause: notice (a send) arrives before the queued message's echo
        await ws1.send_text("pause-me")
        await ws1.send_text("queued")
        assert "while-paused" in await ws1.recv_text()
        assert "chat: queued" in await ws1.recv_text()
        await ws1.close()
        await ws2.close()


async def test_sse_tutorial_resume_last_event_id() -> None:
    app = darter.App(docs=False)
    app.sessions.append("s1", "token", "one")
    app.sessions.append("s1", "token", "two")
    app.sessions.append("s1", "token", "three")

    @app.sse("/chat/{session_id}/events", keepalive=15)
    async def events(request, session_id: str):
        cursor = int(request.last_event_id() or 0)
        for e in app.sessions.events(session_id, after_seq=cursor):
            yield darter.SSEEvent(data=e.data, event=e.type, id=str(e.seq))

    async with TestClient(app) as client:
        fresh = await client.request("GET", "/chat/s1/events")
        assert "data: one" in fresh.text() and "id: 3" in fresh.text()
        resumed = await client.request(
            "GET", "/chat/s1/events", headers={"last-event-id": "1"})
        assert "data: one" not in resumed.text()
        assert "data: two" in resumed.text()
        assert resumed.headers.get("x-last-event-id-seen") == "1"


def test_di_tutorial_scopes_and_override_reset() -> None:
    from darter.testing import TestClient as SyncClient

    counts = {"app": 0, "request": 0, "transient": 0}

    class Pool:
        pass

    class Session:
        pass

    class Token:
        pass

    def make_pool() -> Pool:
        counts["app"] += 1
        return Pool()

    def make_session() -> Session:
        counts["request"] += 1
        return Session()

    def make_token() -> Token:
        counts["transient"] += 1
        return Token()

    app = darter.App(docs=False)
    app.provide(Pool, make_pool, scope="app")
    app.provide(Session, make_session, scope="request")
    app.provide(Token, make_token, scope="transient")

    @app.get("/x")
    async def x(pool: Pool = darter.DI(Pool),  # noqa: B008
                s1: Session = darter.DI(Session),  # noqa: B008
                s2: Session = darter.DI(Session),  # noqa: B008
                t1: Token = darter.DI(Token),  # noqa: B008
                t2: Token = darter.DI(Token)):  # noqa: B008
        return {"session_shared": s1 is s2, "token_shared": t1 is t2}

    with SyncClient(app) as client:
        assert client.get("/x").json() == {"session_shared": True,
                                           "token_shared": False}
        assert client.get("/x").status_code == 200
    assert counts == {"app": 1, "request": 2, "transient": 4}


def test_config_tutorial_deep_merge_override(monkeypatch) -> None:
    # DARTER_DB__POOL deep-merges: db.url from the base survives.
    monkeypatch.setenv("DARTER_DB__POOL", "20")
    app = darter.App(config={"db": {"url": "sqlite:///dev.db", "pool": 1},
                             "log_level": "debug"})
    assert app.config.db.url == "sqlite:///dev.db"
    assert app.config.db.pool == 20
    assert app.config.log_level == "debug"


def test_modern_apps_tutorial_snippets(tmp_path) -> None:
    """docs/tutorial/modern-apps.md: lifespan, background, static_files,
    request-id/gzip/rate-limit, templates, cookies, auth helpers."""
    import contextlib
    import gzip
    import threading

    from darter import BackgroundTask, BackgroundTasks, Depends
    from darter.testing import TestClient as SyncClient

    events: list[str] = []
    emailed = threading.Event()

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("lifespan-enter")
        yield {"pool": "POOL"}
        events.append("lifespan-exit")

    def send_welcome_email(user_id: int) -> None:
        events.append(f"email-{user_id}")
        emailed.set()

    def engine(name: str, context: dict) -> str:
        return f"<h1>{name}: {context['user']}</h1>"

    (tmp_path / "index.html").write_text("<h1>home</h1>")
    (tmp_path / "site.css").write_text("body { color: red; }")

    app = darter.App(docs=False, lifespan=lifespan, templates=engine)
    app.add_request_id()
    app.add_gzip(minimum_size=100)
    app.static_files("/static", tmp_path)

    @app.on_startup
    async def warm_cache():
        events.append("startup")

    @app.on_shutdown
    async def flush_metrics():
        events.append("shutdown")

    @app.get("/")
    async def index(request):
        return {"pool": request.app.state["pool"],
                "request_id": request.state["request_id"]}

    @app.post("/signup", status_code=201)
    async def signup(background: BackgroundTasks):
        background.add_task(send_welcome_email, 42)
        return 201, {"id": 42}

    @app.get("/report")
    async def report():
        return darter.Response.json(
            {"ok": True, "data": "x" * 500},
            background=BackgroundTask(lambda: events.append("report-bg")))

    @app.get("/page")
    async def page(request):
        return app.render("index.html", {"user": "Ada"}, request=request)

    @app.get("/login")
    async def login():
        response = darter.Response.json({"ok": True})
        response.set_cookie("session", "abc123", max_age=3600,
                            same_site="lax", secure=True)
        return response

    @app.get("/logout")
    async def logout():
        return darter.Response.json({"ok": True}).delete_cookie("session")

    app.add_security_scheme("api_key",
                            darter.api_key(name="X-API-Key",
                                           in_="header"))

    @app.get("/key", security="api_key")
    async def by_key(identity=Depends(  # noqa: B008
            darter.api_key_dependency(keys={"s3cret"}))):  # noqa: B008
        return {"identity": identity}

    async def check_token(token: str):
        return {"user": "ada"} if token == "good" else None

    @app.get("/bearer")
    async def by_bearer(user=Depends(  # noqa: B008
            darter.bearer_dependency(verify=check_token))):  # noqa: B008
        return user

    with SyncClient(app) as client:
        resp = client.get("/", headers={"x-request-id": "trace-1"})
        assert resp.json() == {"pool": "POOL", "request_id": "trace-1"}
        assert resp.headers["x-request-id"] == "trace-1"
        assert client.post("/signup").status_code == 201
        assert emailed.wait(timeout=5)
        gz = client.get("/report", headers={"accept-encoding": "gzip"})
        assert gz.headers["content-encoding"] == "gzip"
        assert b'"ok":true' in gzip.decompress(gz.content) or \
            b'"ok": true' in gzip.decompress(gz.content)
        assert client.get("/static/site.css").text == \
            "body { color: red; }"
        assert client.get("/static/").text == "<h1>home</h1>"
        assert client.get("/page").text == "<h1>index.html: Ada</h1>"
        login = client.get("/login")
        assert "session=abc123" in login.headers["set-cookie"]
        assert "SameSite=Lax" in login.headers["set-cookie"]
        logout = client.get("/logout")
        assert logout.headers["set-cookie"].startswith("session=;")
        assert client.get("/key").status_code == 401
        assert client.get(
            "/key", headers={"x-api-key": "s3cret"}).json() == \
            {"identity": "s3cret"}
        assert client.get("/bearer").status_code == 401
        assert client.get(
            "/bearer",
            headers={"authorization": "Bearer good"}).json() == \
            {"user": "ada"}
    assert events[:2] == ["lifespan-enter", "startup"]
    assert events[-2:] == ["shutdown", "lifespan-exit"]
    assert "email-42" in events and "report-bg" in events

    # Rate limit snippet shape (separate app so it cannot throttle above).
    limited = darter.App(docs=False)
    limited.add_rate_limit(limit=2, window=60)

    @limited.get("/")
    async def limited_index():
        return {"ok": True}

    with SyncClient(limited) as client:
        assert client.get("/").status_code == 200
        assert client.get("/").status_code == 200
        resp = client.get("/")
        assert resp.status_code == 429
        assert int(resp.headers["retry-after"]) >= 1
        # Health/readiness never throttled.
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200


def test_ecs_docs_app_snippet() -> None:
    """docs/ecs.md app side: proxy_headers, drain timers, health vs
    readiness, request-id. (Task-definition JSON is illustrative.)"""
    import contextlib

    from darter.testing import TestClient as SyncClient

    @contextlib.asynccontextmanager
    async def lifespan(app):
        yield {"pool": object()}

    app = darter.App(
        docs=False,
        lifespan=lifespan,
        proxy_headers=True,
        shutdown_delay=5,
        shutdown_timeout=15,
        idle_timeout=65,
        request_timeout=30,
    )
    app.add_request_id()
    app.add_readiness_check("db", lambda: True)

    @app.get("/")
    async def hello(request):
        return {"hello": "world", "client_ip": request.client_ip,
                "scheme": request.scheme}

    with SyncClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").status_code == 200
        resp = client.get("/", headers={
            "x-forwarded-for": "203.0.113.7",
            "x-forwarded-proto": "https",
            "x-request-id": "ecs-1",
        })
        assert resp.json() == {"hello": "world",
                               "client_ip": "203.0.113.7",
                               "scheme": "https"}
        assert resp.headers["x-request-id"] == "ecs-1"


def test_modern_apps_cli_flags_parse() -> None:
    """docs/tutorial/modern-apps.md CLI lines parse as documented."""
    from darter.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(
        ["run", "app:app", "--host", "0.0.0.0", "--port", "8000",
         "--workers", "2"])
    assert (args.target, args.host, args.port, args.workers) == \
        ("app:app", "0.0.0.0", 8000, 2)
    args = parser.parse_args(["run", "app:create_app", "--factory",
                              "--env", "prod", "--app-dir", "src",
                              "--reload"])
    assert args.factory and args.env == "prod"
    assert args.app_dir == "src" and args.reload


def test_how_do_i_feature_map_snippets() -> None:
    """docs/how-do-i.md + routes.md: catch-all, Query/Header injection,
    redirect/empty/html responses, templates, form post, readiness."""
    from darter.testing import TestClient as SyncClient

    app = darter.App()
    app.set_templates(lambda name, ctx: f"<h1>{ctx['user']}</h1>")

    @app.get("/files/{file_path:path}")
    async def serve(file_path: str):
        return {"path": file_path}

    @app.get("/q")
    async def q(limit: int = darter.Query(10, alias="n"),
                x_token: str = darter.Header("anon")):
        return {"limit": limit, "token": x_token}

    @app.get("/redir")
    async def redir():
        return darter.Response.redirect("/q", status=307)

    @app.get("/empty")
    async def empty():
        return darter.Response.empty()

    @app.get("/html")
    async def html():
        return app.render("index.html", {"user": "Ada"})

    @app.post("/form")
    async def form(request):
        return await request.form()

    app.add_readiness_check("db", lambda: True)

    with SyncClient(app) as client:
        assert client.get("/files/a/b.txt").json() == {"path": "a/b.txt"}
        assert client.get("/q?n=3", headers={"x-token": "s"}).json() == \
            {"limit": 3, "token": "s"}
        assert client.get("/redir").status_code == 307
        assert client.get("/empty").status_code == 204
        assert client.get("/html").text == "<h1>Ada</h1>"
        assert client.get("/readyz").json()["status"] == "ready"
        resp = client.post(
            "/form", body="a=1&b=2",
            headers={"content-type": "application/x-www-form-urlencoded"})
        assert resp.json() == {"a": "1", "b": "2"}
