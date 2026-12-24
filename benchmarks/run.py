"""Benchmark runner: darter vs FastAPI vs Litestar, hello-JSON.

Starts each server as a subprocess, drives it with an asyncio
keep-alive client (50 connections, sequential requests per connection),
and reports req/s + p50/p99. Method limits, stated plainly: client and
server share this box, and the Python client can itself become the
bottleneck at high RPS (especially for the Rust fast path) — treat
numbers as same-box comparisons, not capacity ceilings. For ceiling
numbers use oha/wrk from another box (see README).

Usage: python benchmarks/run.py [--seconds 5] [--conns 50]
       [--repeats 1] [--warmup 1] [--only darter,litestar]
--only takes comma-separated substrings matched against case names.
Each repeat re-warms up on the same server process; repeats exist to
show run-to-run variance (p99 on a shared VM is noisy — one run is
not a tail claim).
Needs: darter installed (Rust core for the rust rows), fastapi,
litestar, uvicorn in the same environment.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def load(port: int, path: str, seconds: float,
               conns: int, body: bytes | None = None) -> tuple[float, float, float, float, int]:
    """Return (req/s, p50 ms, p95 ms, p99 ms, errors)."""
    deadline = time.perf_counter() + seconds
    latencies: list[float] = []
    errors = 0
    if body is None:
        request = (f"GET {path} HTTP/1.1\r\nhost: x\r\n"
                   "connection: keep-alive\r\n\r\n").encode()
    else:
        request = (f"POST {path} HTTP/1.1\r\nhost: x\r\n"
                   "connection: keep-alive\r\n"
                   "content-type: application/json\r\n"
                   f"content-length: {len(body)}\r\n\r\n").encode() + body

    async def worker() -> None:
        nonlocal errors
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            errors += 1
            return
        try:
            while time.perf_counter() < deadline:
                start = time.perf_counter()
                writer.write(request)
                await writer.drain()
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                chunked = False
                for line in head.split(b"\r\n"):
                    low = line.lower()
                    if low.startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                    elif low.startswith(b"transfer-encoding:") and b"chunked" in low:
                        chunked = True
                if chunked:
                    while True:
                        size_line = await reader.readline()
                        size = int(size_line.strip().split(b";")[0], 16)
                        if size == 0:
                            await reader.readline()
                            break
                        await reader.readexactly(size + 2)
                elif length:
                    await reader.readexactly(length)
                if not head.startswith((b"HTTP/1.1 200", b"HTTP/1.1 201")):
                    errors += 1
                latencies.append((time.perf_counter() - start) * 1000)
        except (OSError, asyncio.IncompleteReadError, ValueError):
            errors += 1
        finally:
            writer.close()

    start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(conns)))
    elapsed = time.perf_counter() - start
    if not latencies:
        return 0.0, 0.0, 0.0, 0.0, errors
    latencies.sort()

    def pct(q: float) -> float:
        return latencies[min(len(latencies) - 1, int(len(latencies) * q))]

    return (len(latencies) / elapsed, statistics.median(latencies),
            pct(0.95), pct(0.99), errors)


def wait_ready(port: int, path: str = "/", timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}{path}", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 - polling until ready
            time.sleep(0.2)
    return False


def run_case(name: str, command: list[str], port: int, path: str,
             seconds: float, conns: int, body: bytes | None = None,
             repeats: int = 1, warmup: float = 1.0) -> None:
    env = dict(os.environ, PYTHONPATH=ROOT)
    proc = subprocess.Popen(command, cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
    try:
        if not wait_ready(port, "/healthz" if path == "/healthz" else "/"):
            print(f"{name:34} FAILED TO START")
            return
        for repeat in range(repeats):
            # Warmup, then measure.
            asyncio.run(load(port, path, warmup, conns, body))
            rps, p50, p95, p99, errors = asyncio.run(
                load(port, path, seconds, conns, body))
            label = name if repeats == 1 else f"{name} #{repeat + 1}"
            print(f"{label:34} {rps:10,.0f} req/s  p50 {p50:6.2f}ms  "
                  f"p95 {p95:6.2f}ms  p99 {p99:6.2f}ms  errors {errors}",
                  flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        # Worker children share the session; make sure none linger.
        subprocess.run(["pkill", "-TERM", "-g", str(proc.pid)],
                       check=False, capture_output=True)
        time.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--conns", type=int, default=50)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--warmup", type=float, default=1.0)
    parser.add_argument("--only", default="",
                        help="comma-separated substrings of case names")
    args = parser.parse_args()
    cores = os.cpu_count() or 1
    py = sys.executable
    print(f"cores={cores} conns={args.conns} seconds={args.seconds} "
          f"client=asyncio-python (same box; see module docstring)")
    cases = [
        ("darter / workers=1",
         [py, "benchmarks/app_darter.py", "18101", "1"], 18101, "/"),
        (f"darter / workers={cores}",
         [py, "benchmarks/app_darter.py", "18101", str(cores)], 18101, "/"),
        ("darter /healthz static workers=1",
         [py, "benchmarks/app_darter.py", "18101", "1"], 18101, "/healthz"),
        (f"darter /healthz static workers={cores}",
         [py, "benchmarks/app_darter.py", "18101", str(cores)],
         18101, "/healthz"),
        ("darter /users/42 workers=1",
         [py, "benchmarks/app_darter.py", "18101", "1"],
         18101, "/users/42?limit=10"),
        ("fastapi / workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_fastapi:app",
          "--port", "18102", "--no-access-log"], 18102, "/"),
        (f"fastapi / workers={cores}",
         [py, "-m", "uvicorn", "benchmarks.app_fastapi:app",
          "--port", "18102", "--no-access-log", "--workers", str(cores)],
         18102, "/"),
        ("litestar / workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_litestar:app",
          "--port", "18103", "--no-access-log"], 18103, "/"),
        (f"litestar / workers={cores}",
         [py, "-m", "uvicorn", "benchmarks.app_litestar:app",
          "--port", "18103", "--no-access-log", "--workers", str(cores)],
         18103, "/"),
    ]
    echo_body = b'{"hello":"world","n":42}'
    cases += [
        ("darter POST /echo workers=1",
         [py, "benchmarks/app_darter.py", "18101", "1"], 18101, "/echo"),
        ("fastapi POST /echo workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_fastapi:app",
          "--port", "18102", "--no-access-log"], 18102, "/echo"),
        ("litestar POST /echo workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_litestar:app",
          "--port", "18103", "--no-access-log"], 18103, "/echo"),
        ("litestar /users/42 workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_litestar:app",
          "--port", "18103", "--no-access-log"], 18103,
         "/users/42?limit=10"),
        ("fastapi /users/42 workers=1",
         [py, "-m", "uvicorn", "benchmarks.app_fastapi:app",
          "--port", "18102", "--no-access-log"], 18102,
         "/users/42?limit=10"),
    ]
    only = [part.strip() for part in args.only.split(",") if part.strip()]
    for name, command, port, path in cases:
        if only and not any(part in name for part in only):
            continue
        run_case(name, command, port, path, args.seconds, args.conns,
                 echo_body if path == "/echo" else None,
                 repeats=args.repeats, warmup=args.warmup)


if __name__ == "__main__":
    main()
