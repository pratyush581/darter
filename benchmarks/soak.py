"""Connection-scale soak: RSS per idle connection, measured in stages.

Opens N keep-alive connections against a Darter server (Rust core when the
wheel is built, Python engine otherwise) and reports the marginal RSS cost
per additional connection at 1K / 5K / N, so the 8-16 KB/conn budget has real
measured numbers on the machine you run it on. The 500K-1M connection target
needs dedicated hardware (file descriptors, ports, memory); this scales as
far as your limits allow.

Usage:
    python benchmarks/soak.py --connections 20000 --output soak-results.md
"""

from __future__ import annotations

import argparse
import resource
import socket
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from compare import _free_port, _read_http_response, _rss_kb, _start, _stop, _wait_ready  # noqa: E402

STAGES = [1000, 5000]


def _raise_fd_limit() -> None:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(max(hard, soft), max(soft, 200_000))
    resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))


def _open_connections(port: int, count: int, existing: list) -> None:
    while len(existing) < count:
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        sock.sendall(
            b"GET /json HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n"
        )
        _read_http_response(sock)
        existing.append(sock)


def _close_all(sockets: list) -> None:
    for sock in sockets:
        try:
            sock.close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--framework", default="darter")
    parser.add_argument("--engine", default="auto",
                        help="rust (default when darter._core is built), python, auto")
    parser.add_argument("--connections", type=int, default=20000)
    parser.add_argument("--settle", type=float, default=1.0,
                        help="seconds to let the server settle between stages")
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    engine = args.engine
    if engine == "auto":
        import importlib.util

        engine = "rust" if importlib.util.find_spec("darter._core") else "python"

    _raise_fd_limit()
    stages = sorted({*STAGES, args.connections})

    port = _free_port()
    process, log = _start(args.framework, engine, port,
                          Path(f"/tmp/darter-soak-{port}.log"))
    sockets: list = []
    rows: list[dict[str, Any]] = []
    try:
        _wait_ready(port)
        previous_rss = _rss_kb(process.pid)
        assert previous_rss is not None, "RSS measurement unavailable (need /proc or psutil)"
        previous_count = 0
        for stage in stages:
            _open_connections(port, stage, sockets)
            time.sleep(args.settle)
            rss = _rss_kb(process.pid)
            assert rss is not None
            marginal = (rss - previous_rss) / (stage - previous_count)
            rows.append({
                "connections": stage,
                "rss_mb": rss / 1024.0,
                "kb_per_conn": marginal,
            })
            print(f"{stage:>7} connections: RSS {rss / 1024:.1f} MB, "
                  f"marginal {marginal:.2f} KB/conn", flush=True)
            previous_rss, previous_count = rss, stage
    finally:
        _close_all(sockets)
        _stop(process, log)

    lines = [
        "## Connection soak",
        "",
        f"- Server: Darter ({engine} engine), loopback.",
        f"- Idle keep-alive connections opened in stages up to "
        f"{args.connections}; marginal RSS per connection between stages "
        "via /proc/*/status (or psutil).",
        "- Loopback proxy for the 8-16 KB/conn target; 500K-1M connections "
        "needs dedicated hardware.",
        "",
        "| Connections | RSS (MB) | marginal KB/conn |",
        "|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(f"| {row['connections']:,} | {row['rss_mb']:.1f} "
                     f"| {row['kb_per_conn']:.2f} |")
    report = "\n".join(lines) + "\n"
    print()
    print(report)
    if args.output:
        Path(args.output).write_text(report)


if __name__ == "__main__":
    main()
