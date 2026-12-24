# Benchmarks

Hello-JSON, keep-alive, access log off everywhere. Same handler shape in
each framework. Numbers are only comparable on the same box, same run:
record CPU, workers, tool, connections, duration with every result.
No inflated claims: a Python handler per request cannot do 1M rps/box;
Rust-served trivial routes are the path to that class of number.

## Apps

- `app_darter.py` — darter (Rust core if wheel installed, else Python engine;
  it prints which). Run: `python benchmarks/app_darter.py [port]`
- `app_fastapi.py` — needs `pip install fastapi uvicorn`.
  Run: `uvicorn benchmarks.app_fastapi:app --port 8001 --no-access-log`
- `app_litestar.py` — needs `pip install litestar uvicorn`.
  Run: `uvicorn benchmarks.app_litestar:app --port 8002 --no-access-log`

Workers: compare workers=1 first, then workers=<cores> for the uvicorn
apps (`--workers N`). Darter Rust-engine multi-process workers are a
documented follow-up (SO_REUSEPORT); Python-engine `workers=` does use
SO_REUSEPORT.

## Load

With [oha](https://github.com/hatoo/oha) or wrk, e.g.:

```bash
oha -z 10s -c 50 --no-tui http://127.0.0.1:8000/
# or
wrk -t4 -c50 -d10s http://127.0.0.1:8000/
```

Also try `/users/42?limit=10` (path param + query) and a 404 path.
Report RPS + p50/p99 + errors, not RPS alone.

## Smoke (no load tool)

`python benchmarks/smoke.py` starts the darter app on an ephemeral port,
fires N keep-alive requests from one client connection pool, and prints
req/s. This measures client+server on loopback with a Python client, so
it understates server capacity — use oha/wrk for real numbers.
