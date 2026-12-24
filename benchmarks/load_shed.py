"""Load-shedding proof: admit -> TTL queue -> 503, plus KB/connection.

Starts benchmarks/app_shed.py (Rust engine when the wheel is installed)
with a small admission cap, then:

1. Idle phase: opens --idle keep-alive connections, holds them, and
   reports server RSS delta per connection (userspace only; kernel
   socket buffers are not in RSS).
2. Ramp phase: fires --conns concurrent /slow (1s handler) requests
   against max_connections/shed_at tiers and counts 200 vs 503 vs
   timeout/error. Queued requests that get a slot within the TTL
   return 200 late; shed ones return 503 + Retry-After immediately.
3. Recovery: after the ramp drains, a fresh request must succeed.

Honest limits: one box, client+server share CPU and the fd limit
(raise `ulimit -n` for bigger ramps). This proves tier behaviour and
per-connection userspace cost at the scale this box allows; it does
not prove 500K-1M connections.

Usage: python benchmarks/load_shed.py [--conns 600] [--idle 1000]
       [--max-connections 200] [--shed-at 0.5] [--queue-timeout 2]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import urllib.request
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18110


def rss_kb(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def wait_ready(timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{PORT}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 - polling until ready
            time.sleep(0.2)
    return False


async def one_request(path: str, timeout: float) -> tuple[str, float]:
    start = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", PORT), timeout)
    except (OSError, asyncio.TimeoutError):
        return "connect_error", time.perf_counter() - start
    try:
        writer.write(f"GET {path} HTTP/1.1\r\nhost: x\r\n"
                     "connection: close\r\n\r\n".encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        status = head.split(b" ", 2)[1].decode()
        return status, time.perf_counter() - start
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
            IndexError):
        return "timeout_or_error", time.perf_counter() - start
    finally:
        writer.close()


async def idle_phase(count: int, pid: int) -> None:
    before = rss_kb(pid)
    writers = []
    opened = 0
    request = (b"GET /healthz HTTP/1.1\r\nhost: x\r\n"
               b"connection: keep-alive\r\n\r\n")
    try:
        for _ in range(count):
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", PORT), 10)
            except (OSError, asyncio.TimeoutError):
                break
            writer.write(request)
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            if length:
                await reader.readexactly(length)
            if not head.startswith(b"HTTP/1.1 200"):
                writer.close()
                break
            writers.append(writer)
            opened += 1
        await asyncio.sleep(1.0)  # let server settle
        during = rss_kb(pid)
        per_conn = (during - before) / opened if opened else 0
        print(f"idle: {opened} keep-alive conns held, server RSS "
              f"{before}KB -> {during}KB, delta {during - before}KB, "
              f"{per_conn:.1f} KB/conn (userspace RSS only)")
    finally:
        for writer in writers:
            writer.close()
        await asyncio.sleep(0.5)


async def ramp_phase(conns: int) -> None:
    start = time.perf_counter()
    results = await asyncio.gather(
        *(one_request("/slow", timeout=15) for _ in range(conns)))
    elapsed = time.perf_counter() - start
    counts = Counter(status for status, _ in results)
    ok_lat = sorted(lat for status, lat in results if status == "200")
    shed_lat = sorted(lat for status, lat in results if status == "503")
    print(f"ramp: {conns} concurrent /slow in {elapsed:.1f}s -> "
          f"{dict(counts)}")
    if ok_lat:
        print(f"  200 latency p50 {ok_lat[len(ok_lat) // 2]:.2f}s "
              f"max {ok_lat[-1]:.2f}s (1s handler + queue wait)")
    if shed_lat:
        print(f"  503 latency p50 {shed_lat[len(shed_lat) // 2]:.2f}s "
              f"max {shed_lat[-1]:.2f}s")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--conns", type=int, default=600)
    parser.add_argument("--idle", type=int, default=1000)
    parser.add_argument("--max-connections", type=int, default=200)
    parser.add_argument("--shed-at", type=float, default=0.5)
    parser.add_argument("--queue-timeout", type=float, default=2.0)
    args = parser.parse_args()

    env = dict(os.environ, PYTHONPATH=ROOT,
               DARTER_QUEUE_TIMEOUT=str(args.queue_timeout))
    proc = subprocess.Popen(
        [sys.executable, "benchmarks/app_shed.py", str(PORT),
         str(args.max_connections), str(args.shed_at)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        if not wait_ready():
            print("server FAILED TO START")
            print(proc.stdout.read() if proc.stdout else "")
            return
        print(f"server pid={proc.pid} max_connections="
              f"{args.max_connections} shed_at={args.shed_at} "
              f"(admit < {int(args.max_connections * args.shed_at)}, "
              f"queue to {args.max_connections}, then 503) "
              f"queue_timeout={args.queue_timeout}s")
        # Idle phase needs headroom above the ramp cap: it runs against
        # the same cap, so opened may stop at the shed tier — that is
        # itself evidence. For a pure KB/conn number pass a big cap.
        asyncio.run(idle_phase(args.idle, proc.pid))
        asyncio.run(ramp_phase(args.conns))
        status, latency = asyncio.run(one_request("/", timeout=5))
        print(f"recovery: GET / -> {status} in {latency:.2f}s "
              f"({'OK' if status == '200' else 'FAILED'})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        subprocess.run(["pkill", "-TERM", "-g", str(proc.pid)],
                       check=False, capture_output=True)


if __name__ == "__main__":
    main()
