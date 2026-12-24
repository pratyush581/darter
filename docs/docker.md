# Docker

Two shapes, uv first:

1. **Your app image (the normal case):** build with the official uv image
   (`ghcr.io/astral-sh/uv`), `uv sync --frozen` from your lockfile, run on
   slim Debian as a non-root user. No Rust toolchain, no compiler — the
   published wheel carries the Rust core.
2. **Building Darter itself from source** (hacking on the framework, or an
   exotic platform): multi-stage maturin wheel build — the
   `examples/Dockerfile` shape, at the bottom of this page.

## How do I run this in production? (the short answers)

| Question | Answer |
|---|---|
| Build + run my app? | `docker build -t my-darter-app .` then `docker run -p 8000:8000 my-darter-app` (uv Dockerfile below) |
| How many workers? | `DARTER_WORKERS` env (read by your `main.py`, passed to `app.run(workers=...)`); start at one per core |
| Config per environment? | Bake `config/{env}.toml` into the image, select with `DARTER_ENV=prod`, secrets via `DARTER_*` env vars — [config](tutorial/config.md#environment-wise-config-files) |
| Logs? | JSON lines on stdout (`DARTER_LOG_FORMAT=json`, the default); let Docker/your platform collect them. `pretty` is for local dev |
| Health checks? | Image `HEALTHCHECK` hits `/healthz` (liveness). Point load-balancer readiness at `/readyz` — [health vs readiness](tutorial/battle-ready.md#health-vs-readiness) |
| TLS / HTTPS? | Terminate at your proxy/load balancer; Darter serves HTTP/1.1 behind it. Mounting under a path: `App(prefix="/api")` |
| Graceful deploys? | `docker stop` sends SIGTERM; Darter flips readiness, drains in-flight requests, exits. Give the platform's kill grace room for the drain |
| Alpine image? | Works, but the Rust wheel is manylinux (glibc) and **cannot load on musl** — you get the pure-Python engine. Use Debian slim for the Rust core; verify with `app.has_rust_core()` |

Production checklist: non-root user (in the example image), `docs=False`
or gated `/docs` if the API surface is sensitive, explicit CORS origins,
`request_timeout` set, upload limits declared, secrets only via env. The
full list: [Battle-ready checklist](tutorial/battle-ready.md#checklist).

Your `main.py`:

```python
import os

import darter

app = darter.App(title="My API")
app.health_route()  # GET /healthz, served in Rust, zero Python crossing


@app.get("/")
async def hello():
    return {"hello": "world"}


if __name__ == "__main__":
    app.run("0.0.0.0", 8000, workers=int(os.environ.get("DARTER_WORKERS", "2")))
```

Your `pyproject.toml` declares the dependency (PEP 621), and `uv.lock`
pins it — commit both:

```toml
[project]
name = "my-app"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["darter>=0.1,<0.2"]   # add [yaml] extra if you use YAML config
```

## Dockerfile with uv (recommended)

```dockerfile
# ---- build stage: uv sync from the lockfile ------------------------------
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS build

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first (cached layer): only pyproject + lockfile, no source.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# Then the app itself.
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---- runtime stage: slim, non-root, venv only ----------------------------
FROM python:3.12-slim AS runtime

RUN useradd --create-home --uid 10001 darter
WORKDIR /app

COPY --from=build --chown=darter:darter /app /app

USER darter
EXPOSE 8000
ENV PATH="/app/.venv/bin:${PATH}" \
    DARTER_WORKERS=2 \
    DARTER_LOG_LEVEL=info \
    DARTER_LOG_FORMAT=json \
    PYTHONUNBUFFERED=1

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1

CMD ["python", "main.py"]
```

Why it is shaped this way:

- **`uv sync --frozen`** installs exactly what `uv.lock` says and fails if
  the lockfile is stale — reproducible builds, no surprise upgrades in
  prod. (`--no-dev` skips dev dependencies; the first sync uses
  `--no-install-project` so the dependency layer stays cached when only
  your source changes.)
- **Cache mount** (`--mount=type=cache,target=/root/.cache/uv`) keeps
  downloaded wheels between builds without baking them into a layer;
  `UV_LINK_MODE=copy` is required because the cache is a different
  filesystem than the venv. `UV_COMPILE_BYTECODE=1` pre-compiles `.pyc`
  so container start is fast.
- **Runtime stage has no uv and no build tools** — just the venv and your
  code, running as non-root. `python main.py` works because the venv is
  on `PATH`; equivalently `uv run --no-sync main.py` in the build image
  shape.
- **Debian slim, not Alpine:** the Rust-core wheel is manylinux/glibc.
  On Alpine (musl) it cannot load and Darter silently falls back to the
  pure-Python engine — same API, slower. If you must use Alpine, accept
  the fallback or build the wheel from source (below), and check
  `app.has_rust_core()` at startup either way.

Build and run:

```bash
docker build -t my-darter-app .
docker run -p 8000:8000 -e DARTER_WORKERS=4 my-darter-app
curl localhost:8000/healthz   # {"status":"ok"}
curl localhost:8000/docs      # Swagger UI
```

Compose:

```yaml
services:
  app:
    build: .
    ports:
      - "8000:8000"
    environment:
      DARTER_WORKERS: "4"        # SO_REUSEPORT worker processes
      DARTER_LOG_LEVEL: "info"   # or debug, or per-module: darter=debug
      DARTER_LOG_FORMAT: "json"  # or pretty for local dev
    restart: unless-stopped
    deploy:
      resources:
        limits:
          memory: 512M
```

Poetry/pip instead of uv? Same multi-stage shape: build stage runs
`poetry install --only main` (exporting a venv) or
`pip install --target`/`pip wheel` from a pinned `requirements.txt`, and
the runtime stage copies the result. The uv version above is the one we
recommend and test.

## Building Darter from source (maturin)

For framework development, pre-PyPI installs, or platforms without a
published wheel: build the Rust-core wheel with maturin, run it on
`python:3.12-slim` as a non-root user. This is `examples/Dockerfile`
(with `examples/docker-compose.yml`):

```dockerfile
# ---- build stage: Rust toolchain + maturin -> abi3 wheel ------------------
FROM python:3.12-slim AS build

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl build-essential \
 && rm -rf /var/lib/apt/lists/*
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --profile minimal
ENV PATH="/root/.cargo/bin:${PATH}"

WORKDIR /src
COPY . .
RUN pip install --no-cache-dir maturin \
 && maturin build --release -m crates/darter-py/Cargo.toml --out /dist

# ---- runtime stage: slim, non-root, wheel only -----------------------------
FROM python:3.12-slim AS runtime

RUN useradd --create-home --uid 10001 darter
WORKDIR /app

COPY --from=build /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl

COPY main.py ./main.py

USER darter
EXPOSE 8000
ENV DARTER_WORKERS=2 \
    DARTER_LOG_LEVEL=info \
    DARTER_LOG_FORMAT=json \
    PYTHONUNBUFFERED=1

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1

CMD ["python", "main.py"]
```

```bash
docker build -f examples/Dockerfile -t my-darter-app .
docker run -p 8000:8000 -e DARTER_WORKERS=4 my-darter-app
```

Notes:

- **Workers**: `DARTER_WORKERS` is read by your `main.py` (above) and
  passed to `app.run(workers=...)` — SO_REUSEPORT processes, one GIL
  each. Rule of thumb: one worker per core.
- **Logs**: JSON lines to stdout by default (queue-backed, off the hot
  path); `DARTER_LOG_FORMAT=pretty` for local dev,
  `DARTER_LOG_LEVEL=darter=debug,my.module=warning` for per-module
  levels. Every request line carries `request_id`; bind your own
  fields with `app.logger.bind_context(user_id=...)`.
- **Pure-Python fallback**: skip the wheel entirely and the same
  `main.py` runs on the Python engine — fine for dev, slower in prod.
  `app.has_rust_core()` tells you which you got.
- The abi3 wheel works on Python ≥3.10, so the runtime stage can use
  any 3.10+ slim (glibc) image.
