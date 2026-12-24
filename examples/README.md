# Examples

Each example is a single `app.py` (no `main.py`, no build step), a
README, and a `smoke_test.py` that runs the app through
`darter.testing.TestClient` and asserts the headline flows. The smoke
tests also run in the main suite (`tests/test_examples.py`), so the
examples cannot silently rot.

| Example | Shows | Run |
|---|---|---|
| [`chat/`](chat/) | Agentic chat: SSE token streaming, session event log + resume, websocket rooms/flow control/`ws.gate` pattern, declarative upload limits | `python examples/chat/app.py` |
| [`crud_sqlite/`](crud_sqlite/) | REST CRUD on stdlib sqlite3: `lifespan` DB open/close, dataclass body validation (422), problem-details 404, `run_blocking` for blocking calls | `python examples/crud_sqlite/app.py` |
| [`upload_service/`](upload_service/) | File upload/download service: declarative `max_size`/`types` (413/415 pre-handler), sha256 receipts, `send_file` Range/206 download, traversal rejection | `python examples/upload_service/app.py` |

Or serve any of them with the CLI (no `app.run()` call needed):

```bash
darter run app:app --app-dir examples/crud_sqlite --port 8000
darter run app:app --app-dir examples/chat --reload   # dev: restart on .py change
```

Smoke tests: `python examples/<name>/smoke_test.py` — each prints
`<name> example smoke: ok` and exits non-zero on failure.

`Dockerfile` + `docker-compose.yml` in this directory are the
build-Darter-from-source container shape; see
[`docs/docker.md`](../docs/docker.md) for the recommended uv image for
your own app and [`docs/ecs.md`](../docs/ecs.md) for ECS Fargate.
