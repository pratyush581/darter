"""Audit: events, redaction, sinks, query, auto-audit middleware."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

import darter
from darter.audit import (
    AuditLog,
    AuditMiddleware,
    CallbackSink,
    JsonlSink,
    MemorySink,
    redact,
)
from darter.http import Headers, Request, Response
from darter.logs import log_context
from darter.tenancy import tenant_context
from darter.testing import TestClient


def test_record_defaults_from_tenant_and_log_context():
    audit = AuditLog()
    with tenant_context("acme"), log_context(request_id="req-1"):
        event = audit.record(actor="u42", action="invoice.refund",
                             resource="invoice:9")
    assert event.tenant_id == "acme" and event.request_id == "req-1"
    assert event.outcome == "success" and event.id
    assert audit.query(actor="u42")[0].action == "invoice.refund"
    assert audit.metrics()["recorded"] == 1


def test_redaction_recursive_bearer_jwt_and_bounds():
    audit = AuditLog()
    event = audit.record(
        actor="u1", action="x", resource="y",
        metadata={
            "password": "hunter2",
            "nested": {"api_key": "sk-1", "amount": 10},
            "note": "used Bearer abc.def-123 to call",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature1",
            "long": "z" * 5000,
            "many": list(range(200)),
        })
    meta = event.metadata
    assert meta["password"] == "***"
    assert meta["nested"] == {"api_key": "***", "amount": 10}
    assert "abc.def-123" not in meta["note"]
    assert meta["jwt"] == "***"
    assert len(meta["long"]) <= 515
    assert len(meta["many"]) == 51  # 50 items + truncation marker
    assert redact({"Authorization": "Bearer x"}) == {"Authorization": "***"}


def test_memory_ring_eviction_and_query_filters():
    sink = MemorySink(maxlen=3)
    audit = AuditLog(sinks=[sink])
    for i in range(5):
        audit.record(actor=f"u{i}", action="order.create",
                     resource=f"order:{i}", tenant_id="acme",
                     outcome="failure" if i == 4 else "success")
    assert sink.metrics() == {"size": 3, "maxlen": 3, "evicted": 2}
    assert [e.actor for e in audit.query()] == ["u4", "u3", "u2"]  # newest first
    assert [e.actor for e in audit.query(outcome="failure")] == ["u4"]
    assert audit.query(action="order.")  # prefix match
    assert audit.query(tenant_id="globex") == []
    assert len(audit.query(limit=10_000)) == 3  # limit capped, no error


def test_jsonl_sink_writes_and_rotates(tmp_path):
    path = tmp_path / "audit.jsonl"
    sink = JsonlSink(str(path), max_bytes=1024)
    audit = AuditLog(sinks=[sink])
    for i in range(30):
        audit.record(actor="u1", action="thing.do", resource=f"r:{i}",
                     metadata={"blob": "x" * 100, "secret": "nope"})
    lines = path.read_text().strip().splitlines()
    assert lines and all(json.loads(line)["actor"] == "u1" for line in lines)
    assert "nope" not in path.read_text()
    assert (tmp_path / "audit.jsonl.1").exists()  # rotated, bounded
    assert sink.metrics()["rotations"] >= 1
    assert sink.metrics()["written"] == 30


async def test_callback_sink_sync_and_async():
    seen = []
    audit = AuditLog(sinks=[CallbackSink(seen.append)])
    audit.record(actor="u1", action="a", resource="r")
    assert seen[0]["action"] == "a"

    async def collect(event):
        seen.append(event)

    audit2 = AuditLog(sinks=[CallbackSink(collect)])
    audit2.record(actor="u1", action="b", resource="r")
    await asyncio.sleep(0.01)
    assert seen[-1]["action"] == "b"


def test_callback_async_without_loop_dropped_and_counted():
    async def collect(event):  # pragma: no cover - never awaited
        pass

    sink = CallbackSink(collect)
    AuditLog(sinks=[sink]).record(actor="u", action="a", resource="r")
    assert sink.dropped_async == 1


def test_sink_failure_fail_open_and_fail_closed():
    def boom(event):
        raise RuntimeError("sink down")

    audit = AuditLog(sinks=[boom, MemorySink()])
    audit.record(actor="u", action="a", resource="r")  # does not raise
    assert audit.metrics()["sink_errors"] == 1
    assert len(audit.query()) == 1  # other sinks still got it

    closed = AuditLog(sinks=[boom], fail_closed=True)
    with pytest.raises(RuntimeError):
        closed.record(actor="u", action="a", resource="r")


def req(method="POST", path="/orders", state=None):
    request = Request(method, path, "HTTP/1.1", Headers())
    if state:
        request.state.update(state)
    return request


async def test_middleware_audits_mutations_only_with_outcomes():
    audit = AuditLog()
    mw = AuditMiddleware(audit)

    async def ok():
        return Response.json({}, status=201)

    await mw(req(state={"auth": {"sub": "u42"}, "request_id": "r1"}), ok)
    await mw(req(method="GET"), ok)  # read: not audited
    event = audit.query()[0]
    assert (event.actor, event.action, event.outcome, event.status) == \
        ("u42", "POST /orders", "success", 201)
    assert event.request_id == "r1" and event.duration_ms is not None
    assert len(audit.query()) == 1

    async def denied():
        return Response.json({}, status=403)

    await mw(req(), denied)
    assert audit.query()[0].outcome == "denied"

    async def raises():
        raise darter.BadRequest("nope")

    with pytest.raises(darter.BadRequest):
        await mw(req(), raises)
    assert audit.query()[0].outcome == "failure"
    assert audit.query()[0].status == 400

    async def explodes():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await mw(req(), explodes)
    assert audit.query()[0].outcome == "error"


async def test_middleware_exclude_and_actor_resolver():
    audit = AuditLog()
    mw = AuditMiddleware(audit, exclude_paths=("/health",),
                         actor_resolver=lambda r: "svc")
    await mw(req(path="/health/ping"), lambda: _ok())
    await mw(req(path="/orders"), lambda: _ok())
    events = audit.query()
    assert len(events) == 1 and events[0].actor == "svc"


async def _ok():
    return Response.json({})


def test_app_integration_auto_audit():
    app = darter.App(docs=False)
    audit = AuditLog()
    app.add_request_id()
    app.add_middleware(AuditMiddleware(audit))

    @app.post("/orders")
    async def create(request):
        request.state["auth"] = {"sub": "u7"}
        return {"ok": True}

    @app.get("/orders")
    async def list_orders():
        return []

    with TestClient(app) as client:
        assert client.post("/orders", json={"x": 1}).status_code == 200
        assert client.get("/orders").status_code == 200
    events = audit.query()
    assert len(events) == 1
    assert events[0].action == "POST /orders"
    assert events[0].request_id  # bound by request-id middleware


def test_concurrent_records_all_land():
    audit = AuditLog(sinks=[MemorySink(maxlen=10_000)])

    def worker(n):
        for i in range(100):
            audit.record(actor=f"u{n}", action="a", resource=f"r:{i}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert audit.metrics()["recorded"] == 1000
    assert len(audit.query(limit=1000)) == 1000
