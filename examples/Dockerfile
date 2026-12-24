# Darter app — multi-stage: build the Rust-core wheel, run slim.
#
#   docker build -f examples/Dockerfile -t my-darter-app .
#   docker run -p 8000:8000 -e DARTER_WORKERS=4 my-darter-app
#
# Your app entry point is main.py exposing `app` (see docs/docker.md).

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

# /healthz is served by the Rust static fast path (app.health_route()).
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1

CMD ["python", "main.py"]
