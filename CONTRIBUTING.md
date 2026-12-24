# Contributing to Darter

Thanks for helping. Darter is a small Python API over a Rust core, with a
pure-Python fallback engine that is also the reference implementation.
Contributions are welcome; the bar is honesty: claims in code, docs, and
benchmarks must be verified, not asserted.

Before you start:

- Read the [Code of Conduct](CODE_OF_CONDUCT.md). Participation means
  upholding it.
- **Security problems are not issues.** Report them privately per
  [SECURITY.md](SECURITY.md).
- Check the [honest status ledger](docs/status.md) and open issues
  first — your bug or feature may already be tracked, and the ledger
  says what is shipped vs partial vs planned.
- For anything bigger than a bug fix, open an issue (feature template)
  and agree the shape before writing lots of code. Small, focused PRs
  merge; sprawling ones stall.
- User-facing changes update [CHANGELOG.md](CHANGELOG.md) under
  **Unreleased** in the same PR (Keep a Changelog format; mark breaking
  changes **Breaking** with a migration note). Versioning is SemVer;
  while `0.x`, minor releases may break APIs.

## Setup

Requirements: Python ≥ 3.10. Rust (stable, with clippy) only if you touch
`crates/` or want the `darter._core` wheel; the Python engine and its test
suite run without it.

```bash
git clone https://github.com/pratyush581/darter
cd darter
python -m venv .venv && . .venv/bin/activate
pip install -e '.[yaml,dev]'     # editable install + YAML extra + dev tools
python -m pytest -q              # Python engine test suite
python examples/chat/app.py          # the agentic chat example
```

To build the Rust core wheel (maturin, abi3):

```bash
pip install "maturin>=1.7,<2"
maturin build --release --out dist -m crates/darter-py/Cargo.toml
pip install dist/*.whl
python -c "import darter; assert darter.App().has_rust_core()"
```

## Commands

| Task | Command |
|---|---|
| Python tests | `python -m pytest -q` — **not** bare `pytest` (the module form guarantees the venv's interpreter and the editable install are what run) |
| One test file | `python -m pytest -q tests/test_http.py` |
| Lint | `ruff check darter tests` |
| Type-check | `mypy darter` |
| Rust tests | `cargo test --workspace --all-targets` |
| Rust lint | `cargo clippy --workspace --all-targets -- -D warnings` |
| Build wheel | `maturin build --release --out dist -m crates/darter-py/Cargo.toml` |
| Benchmarks | `python benchmarks/run.py [--seconds 5] [--conns 50]` (needs `fastapi`, `litestar`, `uvicorn` installed for the comparison rows) |
| Benchmark smoke | `python benchmarks/smoke.py` |
| Docs preview | `pip install "mkdocs-material>=9.5,<10"` once, then `mkdocs serve` |
| Docs build (CI gate) | `mkdocs build --strict` |

CI (`.github/workflows/ci.yml`) runs cargo test + clippy, builds and
smoke-tests the wheel, and runs pytest on Python 3.10–3.13 with ruff/mypy
on 3.12. Docs deploy to GitHub Pages from `main`
(`.github/workflows/docs.yml`, `mkdocs build --strict`).

## Architecture map

```
darter/               Python API (pure Python, stdlib only)
  app.py              App, routing decorators, DI wiring, dispatch, WsFacade
  http.py             asyncio HTTP/1.1 engine (fallback), Request/Response/Headers
  router.py           router + params (hash + trie, route ids)
  websocket.py        ws framing, flow control, rooms (Python engine)
  sse.py              SSEEvent, sse_response
  files.py            multipart parser, upload guard, send_file (Range)
  di.py               providers, scopes, lazy proxy
  config.py           YAML/TOML/JSON config, env overrides, typed validation
  runtime.py          retry, CircuitBreaker, Upstream, Scheduler, Shedder
  sessions.py         event-sourced in-memory session log
  errors.py           HTTPError hierarchy, error-handler registry
  logs.py             structured JSON logging, access-log settings
crates/darter-core/   Rust core: server, http1, router, ws, sse, multipart
crates/darter-py/     PyO3 bindings: Rust event loop calling Python handlers
tests/                pytest suite (real sockets, Python engine via app.serve)
benchmarks/           hello-JSON comparison harness + recorded numbers
examples/chat/app.py      agentic chat example (ws + SSE + upload + resume)
docs/                 MkDocs site; status.md is the honest-state ledger
```

Invariants worth knowing before you change anything:

- **Route-id dispatch, no double routing.** The Rust router resolves
  method+path to a route id; Python dispatches by that id and never
  re-routes. Do not reintroduce a second routing pass on either side.
- **Static fast path bypasses Python.** `health_route()` /
  `static_route(...)` / `@app.static(...)` responses are prebuilt bytes
  served without handler, middleware, DI, or access log — on the Rust
  engine without crossing into Python at all.
- **Access log is off by default** on both engines (opt-in via
  `App(access_log=...)`, config, or `DARTER_ACCESS_LOG`); benchmarks run
  with it off everywhere.
- **Same API on both engines.** The Python engine is the reference
  implementation and the fallback; a feature that only works with the
  Rust wheel (or only without it) is a bug or must be labelled partial in
  [`docs/status.md`](docs/status.md).
- `app.serve()` is always the Python engine; `app.run()` picks Rust when
  `darter._core` is importable. Tests serve via `app.serve("127.0.0.1", 0)`.

## Pull request rules

1. **Verify claims.** "Shipped" means the code path exists, is reachable
   through the public API, and has a test. If you add or change behaviour,
   add or update a test in `tests/` (real sockets where the behaviour is
   on the wire) and run `python -m pytest -q`, `ruff check darter tests`,
   and `mypy darter`; Rust changes also need
   `cargo test --workspace --all-targets` and clippy clean.
2. **Update [`docs/status.md`](docs/status.md)** in the same PR whenever shipped/partial/
   planned status changes — including when your change makes an existing
   claim *less* true. The status ledger is the contract; README and site
   copy must not outrun it.
3. **Docs snippets are tested.** Every code snippet you add or touch in
   `README.md` or `docs/` must actually run against the current API
   (paste it into a scratch file and execute it; for server snippets,
   serve on an ephemeral port and make the request). Watch the known
   traps: `send_file` must be awaited, websocket `receive()` close is a
   3-tuple, `retry`/`CircuitBreaker`/`Upstream` import from
   `darter.runtime`, declarative upload limits are not enforced on
   `stream_body=True` routes.
4. **Benchmarks come with method.** Any number in a PR, README, or docs
   must state box/CPU, workers, tool, connections, duration, warmup, and
   whether the access log was off — and must be reproducible with
   `benchmarks/run.py` or a stated oha/wrk command. Same-box comparisons
   are not capacity ceilings; say so. No number without its method, and
   no extrapolating to 1M req/s or 500K connections from a laptop run.
5. **Never invent API surface in docs.** Document absences as absences
   (no `app.url_for`, no APIRouter grouping, no
   TLS/HTTP2 yet) rather than implying FastAPI parity. CORS, security
   schemes, problem details, header/cookie injection, DI teardown,
   lifespan/on_shutdown, built-in middleware, static_files,
   background tasks, templates, auth helpers and
   OpenAPI/body validation exist — don't document them as absent either.
   Signatures in [`docs/api.md`](docs/api.md) are exact, defaults included; if you change
   a signature, update the reference in the same PR.
6. **Keep the footprint tiny.** No new runtime dependencies without a
   strong reason (the current set: `tomli` on Python 3.10, PyYAML only via
   the `yaml` extra). Prefer stdlib; prefer deleting code to adding it.
7. **Small, focused PRs.** One behaviour change per PR, with the test,
   docs, and status updates that belong to it. Note engine differences
   (Rust vs Python) explicitly in the PR description when they exist.

## Releasing (PyPI)

Not yet published; the name `darter` was verified free on PyPI on
2026-12-23 and the version is `0.1.0` in both `pyproject.toml` files
and `Cargo.toml`. The release workflow is prepared but inactive in
[`release.yml.to-add`](release.yml.to-add) (rich-rs/PyO3
maturin-action flow: abi3 wheels for macOS aarch64, Linux
x86_64/aarch64, Windows x86_64, plus sdist, GitHub Release, twine
upload). To publish: move it to `.github/workflows/release.yml`, add
the `PYPI_API_TOKEN` repository secret, then tag `v0.1.0` — the
file's header comment is the full checklist. Local dry run:
`maturin sdist -m crates/darter-py/Cargo.toml --out dist`,
`maturin build --release -m crates/darter-py/Cargo.toml --out dist`,
`twine check dist/*`. Never upload the root pyproject's setuptools
wheel/sdist (pure-Python, same name+version, sdist filename
collides); PyPI gets exactly the maturin artifacts.
