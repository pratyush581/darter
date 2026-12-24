"""Load-shedding proof app: slow handler + admission tiers.

Usage: python benchmarks/app_shed.py [port] [max_connections] [shed_at]
Env: DARTER_HANDLER_LOOPS, DARTER_QUEUE_TIMEOUT.
"""

from __future__ import annotations

import asyncio
import os
import sys

import darter

port = int(sys.argv[1]) if len(sys.argv) > 1 else 18110
max_connections = int(sys.argv[2]) if len(sys.argv) > 2 else 200
shed_at = float(sys.argv[3]) if len(sys.argv) > 3 else 0.5

app = darter.App(
    handler_loops=int(os.environ.get("DARTER_HANDLER_LOOPS", "1")),
    max_connections=max_connections,
    shed_at=shed_at,
    queue_timeout=float(os.environ.get("DARTER_QUEUE_TIMEOUT", "2")),
)
app.health_route()


@app.get("/slow")
async def slow():
    await asyncio.sleep(1.0)
    return {"ok": True}


@app.get("/")
async def index():
    return {"hello": "world"}


if __name__ == "__main__":
    print(f"engine={'rust' if app.has_rust_core() else 'python'} "
          f"max_connections={max_connections} shed_at={shed_at}",
          flush=True)
    app.run("127.0.0.1", port)
