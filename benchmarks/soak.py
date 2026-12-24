"""Soak test: sustained + churn + slow clients, RSS/fd leak check.

Starts a darter server subprocess (this file with ``--serve PORT``;
Rust core if the wheel is installed, else the Python engine — it prints
which), drives it for ``--seconds`` (default 90) with three client
classes sharing the box:

- sustained: N keep-alive connections looping ``GET /`` /
  ``POST /echo`` / ``GET /slow`` (0.2s handler) with no think time;
- churn: M workers repeatedly opening a connection, making 1-3
  requests, and closing it (connection setup/teardown pressure);
- slow: K clients that trickle request headers/body a few bytes at a
  time, hold idle connections, or abort mid-request (slow-loris shape).

Server RSS (``/proc/<pid>/status`` VmRSS) and open-fd count
(``/proc/<pid>/fd``) are sampled before (after warmup + settle),
during (every 5s), and after (clients stopped + settle). Workers=1, so
one server pid. Linux-only sampling; elsewhere RSS/fd report as n/a
and the verdict rests on errors alone.

Verdict (exit code 0 = pass): FAIL if any client saw a 5xx/unexpected
error, if fds after exceed fds before by more than 4 (sockets not
released), or if RSS after exceeds RSS before by more than
max(20 MiB, 50%) — RSS alone is a weak leak signal (allocator arenas
rarely return memory to the OS), so the threshold is deliberately
loose and the fd count is the strict check. Peak-during numbers are
reported for context, not judged: buffers for in-flight connections
are supposed to exist while clients are connected.

Usage: python benchmarks/soak.py [--seconds 90] [--sustained 20]
       [--churn 10] [--slow 8] [--port 18111]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# -- server side (subprocess) ------------------------------------------------

def serve(port: int) -> None:
    sys.path.insert(0, ROOT)
    import darter

    app = darter.App(docs=False)
    app.health_route("/healthz")

    @app.get("/")
    async def hello():
        return {"hello": "world"}

    @app.post("/echo")
    async def echo(request):
        return {"got": await request.json()}

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(0.2)
        return {"slow": True}

    print(f"soak server: {'rust' if app.has_rust_core() else 'python'} "
          f"engine on :{port}", flush=True)
    app.run("127.0.0.1", port, workers=1)


# -- sampling ------------------------------------------------------------------

def sample(pid: int) -> tuple[float | None, int | None]:
    """(RSS MiB, fd count) for pid, or (None, None) off Linux."""
    try:
        rss_kib = None
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    rss_kib = int(line.split()[1])
                    break
        fds = len(os.listdir(f"/proc/{pid}/fd"))
        return (rss_kib / 1024 if rss_kib is not None else None), fds
    except OSError:
        return None, None


# -- clients -------------------------------------------------------------------

class Stats:
    def __init__(self) -> None:
        self.requests = 0
        self.errors = 0
        self.statuses: dict[int, int] = {}

    def record(self, status: int) -> None:
        self.requests += 1
        self.statuses[status] = self.statuses.get(status, 0) + 1
        if status >= 500:
            self.errors += 1


async def read_response(reader: asyncio.StreamReader) -> int:
    head = await reader.readuntil(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    length, chunked = 0, False
    for line in head.split(b"\r\n"):
        low = line.lower()
        if low.startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
        elif low.startswith(b"transfer-encoding:") and b"chunked" in low:
            chunked = True
    if chunked:
        while True:
            size = int((await reader.readline()).strip().split(b";")[0], 16)
            if size == 0:
                await reader.readline()
                break
            await reader.readexactly(size + 2)
    elif length:
        await reader.readexactly(length)
    return status


GET = b"GET / HTTP/1.1\r\nhost: x\r\nconnection: keep-alive\r\n\r\n"
SLOW = b"GET /slow HTTP/1.1\r\nhost: x\r\nconnection: keep-alive\r\n\r\n"
ECHO_BODY = b'{"hello":"world","n":42}'
ECHO = (b"POST /echo HTTP/1.1\r\nhost: x\r\nconnection: keep-alive\r\n"
        b"content-type: application/json\r\ncontent-length: "
        + str(len(ECHO_BODY)).encode() + b"\r\n\r\n" + ECHO_BODY)


async def sustained(port: int, deadline: float, stats: Stats,
                    seed: int) -> None:
    requests = [GET, ECHO, GET, ECHO, SLOW]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        stats.errors += 1
        return
    i = seed
    try:
        while time.monotonic() < deadline:
            writer.write(requests[i % len(requests)])
            i += 1
            await writer.drain()
            stats.record(await asyncio.wait_for(
                read_response(reader), timeout=10))
    except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError,
            ValueError):
        if time.monotonic() < deadline:
            stats.errors += 1
    finally:
        writer.close()


async def churn(port: int, deadline: float, stats: Stats) -> None:
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port)
            try:
                for request in (GET, ECHO, GET):
                    if time.monotonic() >= deadline:
                        break
                    writer.write(request)
                    await writer.drain()
                    stats.record(await asyncio.wait_for(
                        read_response(reader), timeout=10))
            finally:
                writer.close()
        except (OSError, asyncio.IncompleteReadError,
                asyncio.TimeoutError, ValueError):
            if time.monotonic() < deadline:
                stats.errors += 1
            await asyncio.sleep(0.05)


async def slow_client(port: int, deadline: float, stats: Stats,
                      seed: int) -> None:
    mode = seed % 3
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port)
            try:
                if mode == 0:
                    # Trickle headers, then complete the request.
                    for chunk in (b"GET / HTTP/1.1\r\n", b"host: x\r\n",
                                  b"connection: keep-alive\r\n", b"\r\n"):
                        writer.write(chunk)
                        await writer.drain()
                        await asyncio.sleep(0.4)
                    stats.record(await asyncio.wait_for(
                        read_response(reader), timeout=10))
                elif mode == 1:
                    # Trickle a POST body.
                    head = ECHO[: -len(ECHO_BODY)]
                    writer.write(head)
                    await writer.drain()
                    for i in range(0, len(ECHO_BODY), 5):
                        writer.write(ECHO_BODY[i:i + 5])
                        await writer.drain()
                        await asyncio.sleep(0.3)
                    stats.record(await asyncio.wait_for(
                        read_response(reader), timeout=10))
                else:
                    # Connect, send a partial request, abort.
                    writer.write(b"GET / HTTP/1.1\r\nhost: x")
                    await writer.drain()
                    await asyncio.sleep(1.5)
            finally:
                writer.close()
        except (OSError, asyncio.IncompleteReadError,
                asyncio.TimeoutError, ValueError):
            if time.monotonic() < deadline:
                stats.errors += 1
            await asyncio.sleep(0.1)
        mode = (mode + 1) % 3


# -- driver --------------------------------------------------------------------

def wait_ready(port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 - polling until ready
            time.sleep(0.2)
    return False


def fmt(value: float | int | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.1f}{unit}" \
        if isinstance(value, float) else f"{value}{unit}"


async def drive(port: int, seconds: float, n_sustained: int,
                n_churn: int, n_slow: int, pid: int,
                samples: list[tuple[float, float | None, int | None]],
                ) -> Stats:
    stats = Stats()
    deadline = time.monotonic() + seconds
    tasks = [asyncio.create_task(sustained(port, deadline, stats, i))
             for i in range(n_sustained)]
    tasks += [asyncio.create_task(churn(port, deadline, stats))
              for _ in range(n_churn)]
    tasks += [asyncio.create_task(slow_client(port, deadline, stats, i))
              for i in range(n_slow)]

    async def sampler() -> None:
        start = time.monotonic()
        while time.monotonic() < deadline:
            rss, fds = sample(pid)
            samples.append((time.monotonic() - start, rss, fds))
            await asyncio.sleep(5)

    tasks.append(asyncio.create_task(sampler()))
    await asyncio.gather(*tasks)
    return stats


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--sustained", type=int, default=20)
    parser.add_argument("--churn", type=int, default=10)
    parser.add_argument("--slow", type=int, default=8)
    parser.add_argument("--port", type=int, default=18111)
    parser.add_argument("--serve", type=int, default=None,
                        help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve is not None:
        serve(args.serve)
        return 0

    env = dict(os.environ, PYTHONPATH=ROOT)
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--serve",
         str(args.port)],
        cwd=ROOT, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        if not wait_ready(args.port):
            print("soak server FAILED TO START")
            return 1
        # Warmup so allocator/route caches reach steady state, then settle.
        warm = asyncio.run(drive(args.port, 3.0, 5, 2, 0, proc.pid, []))
        time.sleep(2)
        rss_before, fd_before = sample(proc.pid)
        print(f"soak: {args.seconds:.0f}s sustained={args.sustained} "
              f"churn={args.churn} slow={args.slow} "
              f"(warmup {warm.requests} req, {warm.errors} errors)")
        print(f"before: RSS {fmt(rss_before, ' MiB')}, fds {fmt(fd_before)}")

        samples: list[tuple[float, float | None, int | None]] = []
        stats = asyncio.run(drive(args.port, args.seconds, args.sustained,
                                  args.churn, args.slow, proc.pid, samples))
        for at, rss, fds in samples:
            print(f"  t+{at:5.0f}s RSS {fmt(rss, ' MiB'):>10}  "
                  f"fds {fmt(fds)}")
        time.sleep(3)  # let the server notice closed sockets and settle
        rss_after, fd_after = sample(proc.pid)
        rss_peak = max((r for _, r, _ in samples if r is not None),
                       default=None)
        fd_peak = max((f for _, _, f in samples if f is not None),
                      default=None)
        print(f"after:  RSS {fmt(rss_after, ' MiB')}, fds {fmt(fd_after)} "
              f"(peak during: RSS {fmt(rss_peak, ' MiB')}, "
              f"fds {fmt(fd_peak)})")
        print(f"requests {stats.requests} "
              f"({stats.requests / args.seconds:.0f}/s), "
              f"errors {stats.errors}, statuses {stats.statuses}")

        failures = []
        if stats.errors:
            failures.append(f"{stats.errors} client errors")
        if fd_before is not None and fd_after is not None \
                and fd_after > fd_before + 4:
            failures.append(
                f"fd leak: {fd_before} -> {fd_after} after settle")
        if rss_before is not None and rss_after is not None \
                and rss_after - rss_before > max(20.0, rss_before * 0.5):
            failures.append(
                f"RSS growth {rss_before:.1f} -> {rss_after:.1f} MiB "
                "exceeds max(20 MiB, 50%)")
        if failures:
            print("SOAK VERDICT: FAIL — " + "; ".join(failures))
            return 1
        print("SOAK VERDICT: PASS — fds returned to baseline, RSS within "
              "allocator-noise bounds, no errors")
        return 0
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        for line in (out or "").splitlines():
            if "soak server" in line or "error" in line.lower():
                print(f"[server] {line}")


if __name__ == "__main__":
    raise SystemExit(main())
