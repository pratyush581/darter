"""Loopback smoke benchmark: darter app + Python keep-alive client.

Understates server capacity (Python client, same box). For real numbers
use oha/wrk per benchmarks/README.md.
"""
import asyncio
import sys
import time

sys.path.insert(0, ".")
from benchmarks.app_darter import app  # noqa: E402


async def main(n: int = 2000, conns: int = 10) -> None:
    server = await app.serve("127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    req = b"GET / HTTP/1.1\r\nhost: x\r\nconnection: keep-alive\r\n\r\n"

    async def worker(count: int) -> int:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        done = 0
        for _ in range(count):
            writer.write(req)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            if length:
                await reader.readexactly(length)
            done += 1
        writer.close()
        return done

    start = time.perf_counter()
    results = await asyncio.gather(*(worker(n // conns) for _ in range(conns)))
    elapsed = time.perf_counter() - start
    total = sum(results)
    print(f"{total} requests, {conns} conns, {elapsed:.2f}s -> {total / elapsed:,.0f} req/s "
          f"(loopback, Python client, engine={'rust' if app.has_rust_core() else 'python'})")
    server.close()
    await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
