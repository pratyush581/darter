# Docker

Multi-stage image: build the Rust-core wheel with maturin, run it on
`python:3.12-slim` as a non-root user, healthcheck against the Rust
static `/healthz` route.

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

`Dockerfile` (also in `examples/Dockerfile`):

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

# ---- runtime stage: slim, non-root, wheel only ----------------------------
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

Build and run:

```bash
docker build -f examples/Dockerfile -t my-darter-app .
docker run -p 8000:8000 -e DARTER_WORKERS=4 my-darter-app
curl localhost:8000/healthz   # {"status":"ok"}
curl localhost:8000/docs      # Swagger UI
```

Compose (`examples/docker-compose.yml`):

```yaml
services:
  app:
    build:
      context: ..
      dockerfile: examples/Dockerfile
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

Notes:

- **Workers**: `DARTER_WORKERS` is read by your `main.py` (above) and
  passed to `app.run(workers=...)` — SO_REUSEPORT processes, one GIL
  each. Rule of thumb: one worker per core.
- **Logs**: JSON lines to stdout by default (queue-backed, off the hot
  path); `DARTER_LOG_FORMAT=pretty` for local dev,
  `DARTER_LOG_LEVEL=darter=debug,my.module=warning` for per-module
  levels. Every request line carries `request_id`; bind your own
  fields with `app.logger.bind_context(user_id=...)`.
- **Pure-Python fallback**: if you skip the Rust build stage and
  `pip install` the source package, the same `main.py` runs on the
  Python engine — fine for dev, slower in prod.
- The abi3 wheel works on Python ≥3.10, so the runtime stage can use
  any 3.10+ slim image.
