"""Benchmark Darter against FastAPI, Litestar and Starlette.

The comparison runs each server in its own process on loopback and uses the
same load generator for all of them:

- throughput + latency: `wrk -t2 -c<connections> -d<seconds>s --latency`
  (falls back to a small asyncio load generator when wrk is not installed)
- memory: RSS delta after opening a fixed number of idle keep-alive
  connections (Linux /proc, or psutil when available)

Usage:
    python benchmarks/compare.py --output benchmarks/results.md
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SERVER = Path(__file__).resolve().with_name("server.py")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CONNECTIONS = 64
DEFAULT_DURATION = 4
DEFAULT_IDLE_CONNECTIONS = 200


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(port: int, path: str, timeout: float = 2.0) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, dict(response.headers), response.read()


def _wait_ready(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            status, _headers, body = _http_get(port, "/json")
            if status != 200 or json.loads(body) != {"message": "hello"}:
                raise RuntimeError("unexpected /json response")
            status, _headers, body = _http_get(port, "/users/42?limit=3")
            if status != 200 or json.loads(body) != {"user_id": 42, "limit": 3}:
                raise RuntimeError("unexpected /users response")
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(0.1)
    raise RuntimeError(f"server on port {port} did not become ready: {last_error}")


def _start(framework: str, engine: str, port: int, log_path: Path) -> tuple[subprocess.Popen[bytes], Any]:
    log = open(log_path, "wb")  # noqa: SIM115
    process = subprocess.Popen(
        [
            sys.executable,
            str(SERVER),
            "--framework",
            framework,
            "--engine",
            engine,
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    return process, log


def _stop(process: subprocess.Popen[bytes], log: Any) -> None:
    try:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    finally:
        log.close()


def _parse_latency(value: str) -> float:
    value = value.strip()
    match = re.match(r"^([0-9.]+)\s*(us|ms|s)$", value)
    if not match:
        raise ValueError(f"unrecognised latency: {value!r}")
    number = float(match.group(1))
    unit = match.group(2)
    if unit == "us":
        return number / 1000.0
    if unit == "s":
        return number * 1000.0
    return number


def _run_wrk(url: str, connections: int, duration: int) -> dict[str, float]:
    wrk = shutil.which("wrk")
    if wrk is None:
        return _run_asyncio_load(url, connections, duration)
    result = subprocess.run(
        [
            wrk,
            "-t2",
            f"-c{connections}",
            f"-d{duration}s",
            "--latency",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=duration + 30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"wrk failed: {result.stderr.strip() or result.stdout.strip()}")
    output = result.stdout
    rps_match = re.search(r"Requests/sec:\s*([0-9.]+)", output)
    if not rps_match:
        raise RuntimeError(f"wrk output did not include Requests/sec:\n{output}")
    p50_match = re.search(r"^\s*50%\s+([0-9.]+\s*(?:us|ms|s))\s*$", output, re.MULTILINE)
    p99_match = re.search(r"^\s*99%\s+([0-9.]+\s*(?:us|ms|s))\s*$", output, re.MULTILINE)
    return {
        "rps": float(rps_match.group(1)),
        "p50_ms": _parse_latency(p50_match.group(1)) if p50_match else float("nan"),
        "p99_ms": _parse_latency(p99_match.group(1)) if p99_match else float("nan"),
        "source": "wrk",
    }


def _run_asyncio_load(url: str, connections: int, duration: int) -> dict[str, float]:
    """Fallback load generator when wrk is unavailable (Python overhead is
    part of the result, so use it only to compare rows from the same run)."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 80
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    payload = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Connection: keep-alive\r\n\r\n"
    ).encode()

    async def worker(deadline: float, counter: list[int], latencies: list[float]) -> None:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            while time.monotonic() < deadline:
                started = time.perf_counter()
                writer.write(payload)
                await writer.drain()
                status_line = await reader.readline()
                if not status_line.startswith(b"HTTP/1.1 200"):
                    raise RuntimeError(f"unexpected status line: {status_line!r}")
                content_length = 0
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        content_length = int(value.strip())
                if content_length:
                    await reader.readexactly(content_length)
                latencies.append((time.perf_counter() - started) * 1000.0)
                counter[0] += 1
        finally:
            writer.close()

    async def run() -> tuple[int, list[float]]:
        deadline = time.monotonic() + duration
        counter = [0]
        latencies: list[float] = []
        await asyncio.gather(
            *(worker(deadline, counter, latencies) for _ in range(connections))
        )
        return counter[0], latencies

    count, latencies = asyncio.run(run())
    latencies.sort()
    p50 = latencies[int(len(latencies) * 0.50)] if latencies else float("nan")
    p99 = latencies[int(len(latencies) * 0.99)] if latencies else float("nan")
    return {
        "rps": count / duration,
        "p50_ms": p50,
        "p99_ms": p99,
        "source": "asyncio",
    }


def _rss_kb(pid: int) -> int | None:
    status = Path(f"/proc/{pid}/status")
    if status.exists():
        for line in status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        return None
    try:
        return int(psutil.Process(pid).memory_info().rss // 1024)
    except Exception:  # noqa: BLE001
        return None


def _read_http_response(sock: socket.socket) -> None:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("connection closed before response headers")
        data.extend(chunk)
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    content_length = 0
    for line in head.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            content_length = int(line.split(b":", 1)[1].strip())
    while len(body) < content_length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk


def _measure_idle_memory(port: int, pid: int, connections: int) -> float | None:
    before = _rss_kb(pid)
    if before is None:
        return None
    sockets: list[socket.socket] = []
    try:
        for _ in range(connections):
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(
                b"GET /json HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n"
            )
            _read_http_response(sock)
            sockets.append(sock)
        time.sleep(0.5)
        after = _rss_kb(pid)
        if after is None:
            return None
        return max(0, after - before) / connections
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def _version(package: str) -> str:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


def _frameworks() -> list[tuple[str, str, str]]:
    frameworks: list[tuple[str, str, str]] = []
    if importlib.util.find_spec("darter._core") is not None:
        frameworks.append(("Darter (Rust core)", "darter", "rust"))
    frameworks.append(("Darter (Python engine)", "darter", "python"))
    for name, module, dist in (
        ("FastAPI + uvicorn", "fastapi", "fastapi"),
        ("Litestar + uvicorn", "litestar", "litestar"),
        ("Starlette + uvicorn", "starlette", "starlette"),
    ):
        if importlib.util.find_spec(module) is not None:
            frameworks.append((name, module, "auto"))
    return frameworks


def _format_ms(value: float) -> str:
    if value != value:  # NaN
        return "n/a"
    return f"{value:.2f} ms"


def _render(results: list[dict[str, Any]], args: argparse.Namespace) -> str:
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "## Benchmark results",
        "",
        f"Measured {date} on {platform.system()} {platform.release()}, "
        f"Python {platform.python_version()}, {os.cpu_count()} CPU(s).",
        "",
        f"- Load: `wrk -t2 -c{args.connections} -d{args.duration}s --latency` "
        f"(or the asyncio fallback when wrk is absent) against loopback.",
        f"- Memory: RSS delta / {args.idle_connections} idle keep-alive connections "
        "after a warm-up, via `/proc/*/status` (or psutil).",
        "- Routes: `/json` returns `{\"message\": \"hello\"}` and "
        "`/users/42?limit=3` returns `{\"user_id\": 42, \"limit\": 3}`.",
        "- `FastAPI`, `Litestar` and `Starlette` all run on uvicorn's default "
        "HTTP/1.1 stack. `Darter (Python engine)` is the pure-Python fallback; "
        "`Darter (Rust core)` uses the PyO3 bridge.",
        "- Absolute numbers depend on the runner; compare rows from this run only.",
        "",
        "| Server | JSON req/s | JSON p50 | JSON p99 | Path+query req/s "
        "| Path p50 | Path p99 | KB per idle conn |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in results:
        memory = row.get("mem_kb")
        memory_text = f"{memory:.2f}" if isinstance(memory, (int, float)) else "n/a"
        lines.append(
            f"| {row['name']} | {row['json']['rps']:,.0f} | "
            f"{_format_ms(row['json']['p50_ms'])} | {_format_ms(row['json']['p99_ms'])} | "
            f"{row['param']['rps']:,.0f} | {_format_ms(row['param']['p50_ms'])} | "
            f"{_format_ms(row['param']['p99_ms'])} | {memory_text} |"
        )
    lines += [
        "",
        "Package versions: "
        + ", ".join(
            f"{package} {_version(package)}"
            for package in ("darter", "fastapi", "litestar", "starlette", "uvicorn")
        )
        + ".",
        "",
        "These are loopback microbenchmarks, not a claim about 500K–1M live "
        "connections; the connection-memory column shows the measured cost of an "
        "idle keep-alive connection on this runner.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=None, help="write the Markdown report here")
    parser.add_argument("--connections", type=int, default=DEFAULT_CONNECTIONS)
    parser.add_argument("--duration", type=int, default=DEFAULT_DURATION)
    parser.add_argument("--idle-connections", type=int, default=DEFAULT_IDLE_CONNECTIONS)
    args = parser.parse_args()

    results: list[dict[str, Any]] = []
    failures: list[str] = []
    frameworks = _frameworks()
    if not any(framework == "darter" for _name, framework, _engine in frameworks):
        raise SystemExit("darter is not importable; install it with pip install -e .")

    with tempfile.TemporaryDirectory() as temp_dir:
        for name, framework, engine in frameworks:
            port = _free_port()
            log_path = Path(temp_dir) / f"{framework}-{engine}.log"
            process, log = _start(framework, engine, port, log_path)
            try:
                _wait_ready(port)
                json_result = _run_wrk(
                    f"http://127.0.0.1:{port}/json",
                    args.connections,
                    args.duration,
                )
                param_result = _run_wrk(
                    f"http://127.0.0.1:{port}/users/42?limit=3",
                    args.connections,
                    args.duration,
                )
                memory = _measure_idle_memory(port, process.pid, args.idle_connections)
                results.append(
                    {
                        "name": name,
                        "json": json_result,
                        "param": param_result,
                        "mem_kb": memory,
                    }
                )
                print(
                    f"{name}: /json {json_result['rps']:,.0f} req/s, "
                    f"/users {param_result['rps']:,.0f} req/s, "
                    f"memory {memory if memory is not None else 'n/a'} KB/conn",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(name)
                print(f"{name}: FAILED: {exc}", file=sys.stderr, flush=True)
                try:
                    log.flush()
                    print(log_path.read_text(errors="replace")[-2000:], file=sys.stderr)
                except OSError:
                    pass
            finally:
                _stop(process, log)

    if not results:
        raise SystemExit("every benchmark failed")

    report = _render(results, args)
    print()
    print(report)
    if args.output:
        output_path = Path(args.output)
        if not output_path.is_absolute():
            output_path = ROOT / output_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")
    if failures:
        raise SystemExit(f"benchmarks failed for: {', '.join(failures)}")


if __name__ == "__main__":
    main()
