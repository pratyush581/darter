"""Kernel overhead micro-benchmark: per-call cost of the rate-limit
check, idempotency begin/complete/replay, and cache hit, for the
Python fallback and (when built) the Rust backend. Also HS256 JWT
verify + AuthMiddleware pass-through (darter.auth is Python on both
engines; RS256/ES256 cost depends on the cryptography build and is
not measured here).

Method: time.perf_counter around N iterations in-process, best of 3
rounds, single thread. These are added-latency numbers per request,
not throughput ceilings. Run:

    python benchmarks/kernel_overhead.py [--iterations 200000]
"""

from __future__ import annotations

import argparse
import asyncio
import time

from darter.auth import JWTVerifier, sign_hs256
from darter.http import Headers, Request, Response
from darter.kernel import (
    IdempotencyMiddleware,
    IdempotencyStore,
    TokenBucketMiddleware,
    TokenBucketRateLimiter,
    cache,
    kernel_backend,
)


def bench(name: str, fn, iterations: int) -> None:
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        for _ in range(iterations):
            fn()
        best = min(best, time.perf_counter() - start)
    print(f"{name:<44} {best / iterations * 1e6:8.2f} us/call "
          f"({iterations / best:,.0f} calls/s)")


def bench_async(name: str, coro_fn, iterations: int) -> None:
    async def run() -> float:
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            for _ in range(iterations):
                await coro_fn()
            best = min(best, time.perf_counter() - start)
        return best

    best = asyncio.run(run())
    print(f"{name:<44} {best / iterations * 1e6:8.2f} us/call "
          f"({iterations / best:,.0f} calls/s)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=100_000)
    args = parser.parse_args()
    n = args.iterations
    print(f"kernel backend available: {kernel_backend()}")

    for backend in ("python", "rust"):
        try:
            limiter = TokenBucketRateLimiter(
                10**9, window=60, backend=backend)
        except RuntimeError:
            print(f"rate limiter [{backend}] skipped (wheel not built)")
            continue
        bench(f"rate limiter try_acquire [{backend}]",
              lambda: limiter.try_acquire("api-key:bench"), n)

        store = IdempotencyStore(backend=backend)
        store.begin("k", "fp")
        store.complete("k", "fp", 201, [("content-type", "application/json")],
                       b'{"ok":true}')
        bench(f"idempotency begin->replay [{backend}]",
              lambda: store.begin("k", "fp"), n)

        counter = [0]

        @cache(ttl=3600, backend=backend)
        def compute(x: int) -> int:
            counter[0] += 1
            return x * 2

        compute(21)
        bench(f"cache hit (sync fn) [{backend}]", lambda: compute(21), n)

    # Middleware-level: full request path through each middleware with
    # a trivial next_call, Python backend (the floor both engines pay
    # for header handling; Rust only replaces the store check).
    request = Request("POST", "/pay", "HTTP/1.1",
                      Headers([("idempotency-key", "bench"),
                               ("x-api-key", "bench-key")]),
                      body=b"{}", client_addr=("127.0.0.1", 1))

    async def next_call() -> Response:
        return Response.json({"ok": True}, status=201)

    rate = TokenBucketMiddleware(10**9, window=60, backend="python")
    bench_async("TokenBucketMiddleware pass-through [python]",
                lambda: rate(request, next_call), n // 2)
    idem = IdempotencyMiddleware(backend="python")
    asyncio.run(idem(request, next_call))  # store the response first
    bench_async("IdempotencyMiddleware replay [python]",
                lambda: idem(request, next_call), n // 2)

    # Auth: HS256 verify (stdlib HMAC; the per-request cost of a
    # bearer-protected route) and the full AuthMiddleware pass.
    secret = "bench-secret-at-least-32-bytes-long!!"
    verifier = JWTVerifier(issuer="https://idp.example.com",
                           audience="https://api.example.com",
                           hs256_secret=secret)
    token = sign_hs256(
        {"iss": "https://idp.example.com",
         "aud": "https://api.example.com", "sub": "u1",
         "exp": 4102444800, "scope": "read:items"}, secret)
    bench_async("JWT HS256 verify", lambda: verifier.verify(token), n // 2)
    auth_request = Request(
        "GET", "/items", "HTTP/1.1",
        Headers([("authorization", f"Bearer {token}")]),
        client_addr=("127.0.0.1", 1))
    auth_mw = verifier.middleware()
    bench_async("AuthMiddleware pass-through (HS256)",
                lambda: auth_mw(auth_request, next_call), n // 2)


if __name__ == "__main__":
    main()
