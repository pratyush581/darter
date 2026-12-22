# Getting started

## Install

Darter needs Python 3.10+.

=== "From a checkout"

    ```bash
    git clone https://github.com/pratyush581/darter
    cd darter
    pip install -e '.[yaml,dev]'
    ```

=== "Rust core wheel"

    The repository build backend is [maturin](https://www.maturin.rs/), so a
    normal editable install builds `darter._core`:

    ```bash
    pip install -e .
    python -c "import darter._core; print('rust core ready')"
    ```

    To build a redistributable wheel:

    ```bash
    maturin build --out dist
    pip install dist/*.whl
    ```

    `darter._core` is an abi3-py310 extension, so one wheel covers Python
    3.10+ on a platform.

=== "Pure Python fallback"

    The Python engine needs no compiler:

    ```bash
    pip install -e . --no-build-isolation
    ```

    When `darter._core` is not importable, `app.run()` uses the pure-Python
    asyncio engine; the API is the same.

## Hello world

```python
import darter

app = darter.App()

@app.get("/hello/{name}")
async def hello(name: str, shout: bool = False):
    return {"hello": name.upper() if shout else name}

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
```

```bash
python app.py
curl 'http://127.0.0.1:8000/hello/darter?shout=true'
# {"hello":"DARTER"}
```

## Test

```bash
pytest -q                     # Python engine test suite (real sockets)
cargo test --workspace        # Rust core test suite
cargo clippy --workspace --all-targets -- -D warnings
```

The CI bridge job builds the extension with `maturin develop` and runs the
full pytest suite with the Rust core driving the Python handlers, so both
engines are exercised.

## Run the example

```bash
python examples/chat.py
```

The example exposes file upload, SSE token streaming, an SSE replay feed and a
resumable websocket. It runs on the same API on both engines.

## Build the docs

```bash
pip install -r requirements-docs.txt
mkdocs serve     # local preview at http://127.0.0.1:8000
mkdocs build     # static site in site/
```

## Publish docs

The `Docs` workflow builds the MkDocs site on every push and uploads the Pages
artifact. To deploy it, enable GitHub Pages once in the repository:
**Settings → Pages → Build and deployment → Source: GitHub Actions**. The
Actions `GITHUB_TOKEN` cannot create the Pages site itself, so the deploy job
runs on `main` once that setting is on (and on `workflow_dispatch`).

## Benchmarks

```bash
pip install -r benchmarks/requirements.txt
python benchmarks/compare.py --output benchmarks/results.md
```

The benchmark script starts Darter, FastAPI, Litestar and Starlette in separate
loopback processes and runs the same `wrk` load against each. See
[Benchmarks](benchmarks.md) for the latest results and the methodology.

## Where to go next

- [HTTP core](http.md) — routes, parameters, errors, middleware, streaming
- [Websockets](websockets.md) — flow control, rooms, resume
- [SSE](sse.md) — typed events and last-event-id resume
- [Uploads & downloads](files.md)
- [Dependency injection](di.md) and [Config](config.md)
