"""Resource benchmark: CPU / RSS / startup / size per framework.

For darter (Rust core), Litestar and FastAPI (both uvicorn[standard]),
workers=1, hello-JSON app (``benchmarks/app_*.py``, access log off):

- startup: process spawn -> first HTTP 200 on ``/``, median of 3
  (includes interpreter start + imports; same box, warm page cache);
- idle: RSS and CPU% over a 5s window after warmup + settle
  (CPU% = percent of ONE core, from /proc/<pid>/stat utime+stime);
- fixed load: a pacing asyncio client targets ~5,000 req/s
  ``GET /`` keep-alive for 10s; achieved req/s is reported, with
  server CPU%, RSS, CPU %-points per 1,000 req/s and CPU µs/request;
- idle connections: RSS delta for N held keep-alive connections
  (one request each, then held idle), reported per connection —
  re-verifies the load-shedding claim of ~6.6 KB/conn for darter;
- sizes: darter wheel file size (``--wheel``, default newest
  ``dist/*.whl``), installed on-disk size of each framework's
  dependency closure in this environment, and a container-image
  *estimate* = python:3.12-slim base (``--base-image-mb``, default
  130 MB uncompressed — an assumption, docker is not available here
  to measure it) + that closure. The estimate is labelled as such;
  the closure sizes are measured.

Method limits, stated plainly: client and server share the box (the
pacing client is light at 5k req/s, but it is not free), RSS is
userspace only (kernel socket buffers excluded, which matters for
the per-connection number), one run on a shared VM — reproduce
before quoting. Linux-only (/proc); needs fastapi, litestar and
uvicorn in the environment:

    python benchmarks/resources.py [--target-rps 5000] [--seconds 10]
        [--idle-conns 2000] [--wheel dist/darter-....whl]
        [--only darter,litestar,fastapi]
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import os
import statistics
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLK_TCK = os.sysconf("SC_CLK_TCK")
GET = b"GET / HTTP/1.1\r\nhost: x\r\nconnection: keep-alive\r\n\r\n"

FRAMEWORKS = {
    "darter": (18121, ["benchmarks/app_darter.py", "{port}", "1"]),
    "litestar": (18122, ["-m", "uvicorn", "benchmarks.app_litestar:app",
                         "--port", "{port}", "--no-access-log"]),
    "fastapi": (18123, ["-m", "uvicorn", "benchmarks.app_fastapi:app",
                        "--port", "{port}", "--no-access-log"]),
}

# Dependency closure whose installed size stands in for "what the
# image must carry" per stack (runtime only, no dev tools).
CLOSURES = {
    "darter": ["darter", "msgspec"],
    "litestar": ["litestar", "uvicorn", "httptools", "uvloop",
                 "msgspec", "anyio", "multidict", "typing_extensions"],
    "fastapi": ["fastapi", "uvicorn", "httptools", "uvloop",
                "starlette", "pydantic", "pydantic_core", "anyio",
                "typing_extensions", "annotated_types"],
}


def rss_mib(pid: int) -> float | None:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None


def cpu_seconds(pid: int) -> float | None:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        # fields[11], fields[12] = utime, stime (stat fields 14, 15).
        return (int(fields[11]) + int(fields[12])) / CLK_TCK
    except (OSError, IndexError, ValueError):
        return None


def start(name: str) -> tuple[subprocess.Popen, int, float]:
    port, template = FRAMEWORKS[name]
    command = [sys.executable] + [part.format(port=port)
                                  for part in template]
    env = dict(os.environ, PYTHONPATH=ROOT)
    t0 = time.perf_counter()
    proc = subprocess.Popen(command, cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
    deadline = t0 + 20
    while time.perf_counter() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/", timeout=2) as resp:
                if resp.status == 200:
                    return proc, port, time.perf_counter() - t0
        except Exception:  # noqa: BLE001 - polling until ready
            time.sleep(0.02)
    proc.kill()
    raise RuntimeError(f"{name} failed to start")


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    subprocess.run(["pkill", "-TERM", "-g", str(proc.pid)],
                   check=False, capture_output=True)
    time.sleep(0.5)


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


async def paced_load(port: int, target_rps: float, seconds: float,
                     conns: int = 25) -> tuple[int, int]:
    """Keep-alive GET / paced to ~target_rps total. (requests, errors)"""
    counts = [0, 0]
    deadline = time.monotonic() + seconds
    interval = conns / target_rps  # per-connection pacing interval

    async def worker() -> None:
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port)
        except OSError:
            counts[1] += 1
            return
        next_slot = time.monotonic()
        try:
            while time.monotonic() < deadline:
                writer.write(GET)
                await writer.drain()
                if await asyncio.wait_for(
                        read_response(reader), timeout=10) == 200:
                    counts[0] += 1
                else:
                    counts[1] += 1
                next_slot += interval
                delay = next_slot - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                elif delay < -interval:
                    next_slot = time.monotonic()  # fell behind; resync
        except (OSError, asyncio.IncompleteReadError,
                asyncio.TimeoutError, ValueError):
            if time.monotonic() < deadline:
                counts[1] += 1
        finally:
            writer.close()

    await asyncio.gather(*(worker() for _ in range(conns)))
    return counts[0], counts[1]


async def hold_idle(port: int, count: int, pid: int) -> float | None:
    """Open count keep-alive connections (one request each), hold them
    idle, sample server RSS, close them all. Returns held RSS MiB.
    Everything happens inside one event loop: writers cannot be closed
    after asyncio.run() has closed it."""
    writers = []

    async def open_one() -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(GET)
        await writer.drain()
        await asyncio.wait_for(read_response(reader), timeout=15)
        writers.append(writer)

    batch = 200
    for i in range(0, count, batch):
        await asyncio.gather(
            *(open_one() for _ in range(min(batch, count - i))))
    await asyncio.sleep(2)
    held = rss_mib(pid)
    for writer in writers:
        writer.close()
    await asyncio.gather(
        *(writer.wait_closed() for writer in writers),
        return_exceptions=True)
    return held


def darter_wheel_uncompressed_mb(wheel: str) -> float:
    """Installed size of the darter wheel itself (sum of entries).

    Used instead of the darter distribution in this environment,
    which may be a partial/editable install; the wheel is what an
    image would actually carry."""
    import zipfile

    with zipfile.ZipFile(wheel) as zf:
        return sum(info.file_size for info in zf.infolist()) / 1e6


def installed_size_mb(distributions: list[str]) -> tuple[float, list[str]]:
    """On-disk size of the named distributions in this environment."""
    from importlib import metadata

    total, missing = 0, []
    for name in distributions:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
            continue
        for entry in dist.files or []:
            try:
                total += os.path.getsize(dist.locate_file(entry))
            except OSError:
                pass
    return total / 1e6, missing


def measure(name: str, args: argparse.Namespace) -> dict:
    # Startup: median of 3 spawn->200 (first also warms page cache).
    startups = []
    proc = port = None
    for _ in range(3):
        proc, port, elapsed = start(name)
        startups.append(elapsed)
        stop(proc)
    proc, port, _ = start(name)
    try:
        # Warmup, then idle window.
        asyncio.run(paced_load(port, 1000, 2.0, conns=10))
        time.sleep(2)
        rss_idle = rss_mib(proc.pid)
        cpu0, t0 = cpu_seconds(proc.pid), time.perf_counter()
        time.sleep(5)
        cpu1, t1 = cpu_seconds(proc.pid), time.perf_counter()
        idle_cpu = (100 * (cpu1 - cpu0) / (t1 - t0)
                    if cpu0 is not None and cpu1 is not None else None)

        # Fixed load.
        cpu0, t0 = cpu_seconds(proc.pid), time.perf_counter()
        requests, errors = asyncio.run(
            paced_load(port, args.target_rps, args.seconds))
        cpu1, t1 = cpu_seconds(proc.pid), time.perf_counter()
        wall = t1 - t0
        achieved = requests / wall
        load_cpu = (100 * (cpu1 - cpu0) / wall
                    if cpu0 is not None and cpu1 is not None else None)
        rss_load = rss_mib(proc.pid)

        # Idle connections (fresh baseline after load settles).
        time.sleep(2)
        rss_before = rss_mib(proc.pid)
        rss_held = asyncio.run(
            hold_idle(port, args.idle_conns, proc.pid))
        per_conn_kb = None
        if rss_before is not None and rss_held is not None:
            per_conn_kb = (rss_held - rss_before) * 1024 / args.idle_conns
        return {
            "startup_s": statistics.median(startups),
            "rss_idle": rss_idle, "idle_cpu": idle_cpu,
            "achieved_rps": achieved, "errors": errors,
            "load_cpu": load_cpu, "rss_load": rss_load,
            "cpu_per_1k": (load_cpu / (achieved / 1000)
                           if load_cpu is not None and achieved else None),
            "cpu_us_per_req": (1e6 * (cpu1 - cpu0) / requests
                               if cpu0 is not None and cpu1 is not None
                               and requests else None),
            "rss_before_conns": rss_before, "rss_held": rss_held,
            "per_conn_kb": per_conn_kb,
        }
    finally:
        stop(proc)


def fmt(value: float | None, digits: int = 1, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.{digits}f}{unit}"


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target-rps", type=float, default=5000)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--idle-conns", type=int, default=2000)
    parser.add_argument("--only", default="darter,litestar,fastapi")
    parser.add_argument("--wheel", default=None,
                        help="darter wheel path (default: newest dist/*.whl)")
    parser.add_argument("--sizes-only", action="store_true",
                        help="only wheel/closure/image-estimate sizes")
    parser.add_argument("--base-image-mb", type=float, default=130.0,
                        help="assumed python:3.12-slim uncompressed MB "
                             "for the image-size estimate")
    args = parser.parse_args()
    names = [n.strip() for n in args.only.split(",") if n.strip()]
    print(f"resources: target {args.target_rps:.0f} req/s hello, "
          f"{args.seconds:.0f}s load, {args.idle_conns} idle conns, "
          f"workers=1, cores={os.cpu_count()}, client shares the box")
    results = {}
    for name in ([] if args.sizes_only else names):
        results[name] = measure(name, args)
        r = results[name]
        print(f"{name}: startup {fmt(r['startup_s'], 2, 's')} | "
              f"idle RSS {fmt(r['rss_idle'], 1, ' MiB')} "
              f"CPU {fmt(r['idle_cpu'], 2, '%')} | "
              f"load {r['achieved_rps']:,.0f} req/s "
              f"(errors {r['errors']}) RSS {fmt(r['rss_load'], 1, ' MiB')} "
              f"CPU {fmt(r['load_cpu'], 1, '%')} "
              f"= {fmt(r['cpu_per_1k'], 2)} %-pts/1k rps, "
              f"{fmt(r['cpu_us_per_req'], 1)} µs CPU/req | "
              f"idle conns RSS {fmt(r['rss_before_conns'], 1)} -> "
              f"{fmt(r['rss_held'], 1, ' MiB')} "
              f"= {fmt(r['per_conn_kb'], 1)} KB/conn")
    wheel = args.wheel
    if wheel is None:
        candidates = sorted(glob.glob(os.path.join(ROOT, "dist", "*.whl")),
                            key=os.path.getmtime)
        wheel = candidates[-1] if candidates else None
    if wheel and os.path.exists(wheel):
        print(f"darter wheel: {os.path.basename(wheel)} "
              f"{os.path.getsize(wheel) / 1e6:.2f} MB")
    else:
        print("darter wheel: not found (build: maturin build --release "
              "-m crates/darter-py/Cargo.toml; or pass --wheel)")
    for name in names:
        if name == "darter" and wheel and os.path.exists(wheel):
            size, missing = installed_size_mb(["msgspec"])
            size += darter_wheel_uncompressed_mb(wheel)
            basis = "wheel contents uncompressed + msgspec installed"
        else:
            size, missing = installed_size_mb(CLOSURES[name])
            basis = "installed in this environment"
        note = f" (missing here: {', '.join(missing)})" if missing else ""
        print(f"{name}: closure {size:.1f} MB ({basis}){note}; "
              f"image estimate ~{args.base_image_mb + size:.0f} MB "
              f"(base python:3.12-slim assumed "
              f"{args.base_image_mb:.0f} MB uncompressed + closure; "
              "docker unavailable, estimate not a measurement)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
