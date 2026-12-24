"""Darter hello-JSON benchmark app. Access log off (default)."""
import os
import sys

import darter

app = darter.App(handler_loops=int(os.environ.get('DARTER_HANDLER_LOOPS', '1')))


@app.get("/")
async def hello():
    return {"hello": "world"}


# Rust fast path: never crosses into Python on the Rust engine.
app.health_route("/healthz")


@app.get("/users/{user_id}")
async def get_user(user_id: int, limit: int = 10):
    return {"user_id": user_id, "limit": limit}


@app.post("/echo")
async def echo(request):
    return {"got": await request.json()}


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    workers = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    print(f"darter engine: {'rust' if app.has_rust_core() else 'python'} "
          f"on :{port} workers={workers}")
    app.run("127.0.0.1", port, workers=workers)
