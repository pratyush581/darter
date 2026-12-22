"""Minimal servers used by the benchmark comparison.

Every framework exposes the same two routes:

    GET /json                       -> {"message": "hello"}
    GET /users/{user_id}?limit=10   -> {"user_id": ..., "limit": ...}

Run one server on a loopback port:

    python benchmarks/server.py --framework fastapi --port 8123
    python benchmarks/server.py --framework darter --engine rust --port 8124
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def build_darter():
    import darter

    app = darter.App(log_level="warning")

    @app.get("/json")
    async def json_route():
        return {"message": "hello"}

    @app.get("/users/{user_id}")
    async def user_route(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    return app


def run_darter(host: str, port: int, engine: str) -> None:
    app = build_darter()
    if engine == "rust":
        if not app.has_rust_core():
            raise SystemExit("darter._core is not installed; build the Rust wheel first")
        app.run(host, port)
        return
    if engine == "auto" and app.has_rust_core():
        app.run(host, port)
        return

    async def serve() -> None:
        server = await app.serve(host, port)
        async with server:
            await server.serve_forever()

    asyncio.run(serve())


def run_fastapi(host: str, port: int) -> None:
    import uvicorn
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/json")
    async def json_route():
        return {"message": "hello"}

    @app.get("/users/{user_id}")
    async def user_route(user_id: int, limit: int = 10):
        return {"user_id": user_id, "limit": limit}

    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


def run_litestar(host: str, port: int) -> None:
    import uvicorn
    from litestar import Litestar, get

    @get("/json")
    async def json_route() -> dict[str, str]:
        return {"message": "hello"}

    @get("/users/{user_id:int}")
    async def user_route(user_id: int, limit: int = 10) -> dict[str, int]:
        return {"user_id": user_id, "limit": limit}

    app = Litestar(route_handlers=[json_route, user_route], logging_config=None)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


def run_starlette(host: str, port: int) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def json_route(request):
        return JSONResponse({"message": "hello"})

    async def user_route(request):
        user_id = int(request.path_params["user_id"])
        limit = int(request.query_params.get("limit", 10))
        return JSONResponse({"user_id": user_id, "limit": limit})

    app = Starlette(
        routes=[
            Route("/json", json_route, methods=["GET"]),
            Route("/users/{user_id:int}", user_route, methods=["GET"]),
        ]
    )
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--framework",
        required=True,
        choices=["darter", "fastapi", "litestar", "starlette"],
    )
    parser.add_argument("--engine", default="auto", choices=["auto", "python", "rust"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    if args.framework == "darter":
        run_darter(args.host, args.port, args.engine)
    elif args.framework == "fastapi":
        run_fastapi(args.host, args.port)
    elif args.framework == "litestar":
        run_litestar(args.host, args.port)
    else:
        run_starlette(args.host, args.port)


if __name__ == "__main__":
    main()
