# ECS Fargate

Running Darter on Amazon ECS Fargate behind an Application Load
Balancer (ALB): what to set in the app, what to set in the task
definition and target group, and how the numbers relate. The general
container shape is in [Docker](docker.md); the production surface
(CORS, readiness, timeouts, prefix mounting) is in
[Battle-ready](tutorial/battle-ready.md). This page is the
Fargate-specific wiring.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Start command? | `CMD ["darter", "run", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]` — SIGTERM drives graceful shutdown |
| Graceful deploys / scale-in? | `App(shutdown_delay=5, shutdown_timeout=15)` + task `stopTimeout: 30` + target-group `deregistration_delay` ~15s (below) |
| ALB health check path? | `/readyz` (readiness: flips 503 during drain). Container `healthCheck` uses `/healthz` (liveness only) |
| How many workers? | Start at workers ≈ task vCPU (table below); state is per-worker |
| Client IP / scheme behind the ALB? | `App(proxy_headers=True)` — trust `X-Forwarded-*` from the ALB only |
| Config / secrets? | `DARTER_ENV=prod` selects `config/prod.toml`; secrets via ECS `secrets` → env vars → `DARTER_*` overrides |
| Logs? | JSON lines on stdout (default) → `awslogs` driver → CloudWatch Logs |
| Graviton (arm64)? | Needs a linux/aarch64 wheel. The release matrix builds one, but it is **unverified until the first release** — see the caveat below |

## The app side

```python
import contextlib

import darter


@contextlib.asynccontextmanager
async def lifespan(app):
    pool = await open_pool()          # your DB/HTTP clients
    yield {"pool": pool}              # -> app.state["pool"]
    await pool.close()


app = darter.App(
    lifespan=lifespan,
    env=None,                # DARTER_ENV selects config/{env}.toml
    config="config/{env}.toml",
    proxy_headers=True,      # trust the ALB's X-Forwarded-For/Proto/Host
    shutdown_delay=5,        # readiness 503, keep serving 5s (deregister)
    shutdown_timeout=15,     # then drain in-flight up to 15s
    idle_timeout=65,         # keep-alive idle; above ALB idle (60s)
    request_timeout=30,      # per-request ceiling -> 504 problem
)
app.add_request_id()         # honor/generate X-Request-ID, bind to logs


@app.get("/")
async def hello():
    return {"hello": "world"}
```

`/healthz` and `/readyz` are auto-installed (opt out with
`health_routes=False`, or register your own — yours wins).
`/healthz` is the static fast path: prebuilt bytes, no Python per
request on the Rust engine. `/readyz` runs your
`app.add_readiness_check(name, fn)` checks (never cached, 503 with
per-check detail on failure) and flips to 503 the moment shutdown
starts. Add readiness checks for dependencies a task truly cannot
serve without (DB reachable), not for every downstream — a flapping
dependency should not drain the whole service.

## Shutdown: the three timers must agree

On deploy/scale-in ECS sends the container **SIGTERM**, waits
`stopTimeout` seconds (default 30, max 120 on Fargate), then SIGKILL.
Darter's sequence on SIGTERM:

1. Readiness flips to 503 immediately; the ALB target group starts
   deregistering the task and stops sending new requests once its
   health check fails / deregistration begins.
2. `shutdown_delay` (5s): the server **keeps serving** existing
   connections while the ALB catches up. In-flight requests and
   keep-alive connections from the ALB are not cut yet.
3. `shutdown_timeout` (15s): stop accepting, close websockets with
   1001, drain in-flight requests, run `on_shutdown` hooks, exit the
   lifespan, tear down app-scope DI. A second SIGTERM force-exits.

Keep `shutdown_delay + shutdown_timeout` **inside** `stopTimeout`
with margin: 5 + 15 = 20 < 30. Set the target group's
`deregistration_delay` (connection draining) to ~15s — long enough
for in-flight requests to finish during steps 2–3, short enough that
deploys are not stuck waiting out the 300s default. If your longest
legitimate request is longer than the drain window, raise all three
together (`stopTimeout` up to 120) rather than letting SIGKILL cut
requests.

Background tasks (`BackgroundTasks`, `app.spawn`) are in-process and
not durable: work that must survive a deploy belongs in a queue
(SQS + a worker), not in the request path. The drain window gives
short background tasks a chance to finish; it does not guarantee it.

## Health checks: ALB vs container

| Check | Path | Why |
|---|---|---|
| ALB target group health check | `/readyz` | Readiness: a draining or dependency-down task leaves rotation (503) while still finishing in-flight work |
| ECS container `healthCheck` | `/healthz` | Liveness only: "is the process wedged?" It must **not** fail during a normal drain, or ECS may kill the task mid-drain |

Suggested target-group settings: interval 10–15s, healthy threshold
2, unhealthy threshold 2–3, matcher `200`. Because `/readyz` flips
503 at SIGTERM, deregistration does not wait for the full unhealthy
threshold in the common case — the `shutdown_delay` covers the gap.

## Workers ≈ vCPU

`workers=N` forks N SO_REUSEPORT worker processes, one GIL each;
rooms, sessions, app-scope DI, scheduler jobs and rate-limit buckets
are per-worker. On Fargate the task CPU is the budget — start at one
worker per vCPU and measure (a mostly-IO app may want fewer workers
and more tasks; a CPU-heavy handler wants the full count):

| Task CPU | vCPU | `--workers` starting point | Memory starting point |
|---:|---:|---:|---:|
| 256 | 0.25 | 1 | 512 MiB |
| 512 | 0.5 | 1 | 1 GiB |
| 1024 | 1 | 1 | 2 GiB |
| 2048 | 2 | 2 | 4 GiB |
| 4096 | 4 | 4 | 8 GiB |

Each worker is a full Python process (plus the Rust core): budget
roughly 30–60 MiB RSS per worker for a small app before your own
caches/pools, and watch CloudWatch `MemoryUtilized` after the first
deploy. Connection state is cheap (~6.6 KB userspace RSS per idle
keep-alive connection measured on the Rust engine — kernel socket
buffers excluded), so connection count is rarely the memory driver;
handler working set is.

## Idle timeouts: ALB 60s vs keep-alive 65s

The ALB idle timeout defaults to **60s**: a connection with no data
for 60s is closed by the ALB. Darter's `idle_timeout` defaults to
**65s** — deliberately above the ALB's, so the server is not the side
that closes a keep-alive connection the ALB is about to reuse (that
race surfaces as sporadic 502s). If you raise the ALB idle timeout,
raise `idle_timeout` above it too.

Long-lived streams need traffic inside the ALB window regardless:

- **SSE**: `keepalive=` on `@app.sse(...)` / `sse_response(...)`
  emits comment pings; use 15s (well inside 60s).
- **Websockets**: the ALB does not ping for you. Send application
  pings (or expect clients to) at least every ~30s, and handle
  reconnect + resume (`?after=N` replay, `Last-Event-ID`) as a normal
  event — deploys close websockets with 1001 during drain.

## Proxy headers: trust, but only the ALB

Behind the ALB the socket peer is the load balancer, so
`request.client_ip`, `request.scheme`, `request.host` and
`request.url` come from `X-Forwarded-For` / `-Proto` / `-Host` /
`-Port` when `App(proxy_headers=True)` (one hop) or
`proxy_headers=2` (ALB + another proxy in front, e.g. CloudFront).
Spoofed earlier `X-Forwarded-For` entries are ignored per hop count;
invalid values fall back to the socket peer.

Only enable this when the task is reachable **only** through the ALB
(security group: ingress from the ALB's security group only). If
clients can reach the task directly, they can forge these headers —
and anything keyed on client IP (rate limiting, audit logs) with
them. `X-Forwarded-Prefix` is never trusted for routing: if the ALB
listener rule mounts the app under a path prefix and forwards the
full path, set `App(prefix="/api")` to match.

TLS terminates at the ALB (ACM certificate on the listener); Darter
serves HTTP/1.1 to the target group. That is the supported shape —
there is no server TLS or HTTP/2 in Darter itself.

## Config, secrets, logs

- Bake `config/{env}.toml` into the image; select with
  `DARTER_ENV=prod` (or `--env prod` on the CLI, which sets it before
  import). A missing env/file fails fast at startup.
- Secrets (DB passwords, API keys) go in the task definition's
  `secrets` (Secrets Manager / SSM Parameter Store), injected as
  environment variables. Name them as `DARTER_*` overrides
  (`DARTER_DB__URL=...`) and they deep-merge over the config file.
  Never log `app.config` — overrides land in the tree. Credential-
  looking log fields are redacted, but that is a seatbelt, not a
  policy.
- Logs are structured JSON lines on **stdout** by default
  (`DARTER_LOG_FORMAT=json`; access log opt-in via
  `DARTER_ACCESS_LOG`). The `awslogs` log driver ships them to
  CloudWatch Logs; filter on `request_id` (bound automatically, and
  honoured from an incoming `X-Request-ID` with `add_request_id()`).
  Set `PYTHONUNBUFFERED=1` in the image so lines are not held in a
  Python buffer.

## Task definition (example)

```json
{
  "family": "my-darter-app",
  "networkMode": "awsvpc",
  "requiresCompatibilities": ["FARGATE"],
  "cpu": "1024",
  "memory": "2048",
  "runtimePlatform": {"cpuArchitecture": "X86_64",
                      "operatingSystemFamily": "LINUX"},
  "executionRoleArn": "arn:aws:iam::<account>:role/ecsTaskExecutionRole",
  "taskRoleArn": "arn:aws:iam::<account>:role/my-darter-app-task",
  "containerDefinitions": [
    {
      "name": "app",
      "image": "<account>.dkr.ecr.<region>.amazonaws.com/my-darter-app:<tag>",
      "essential": true,
      "command": ["darter", "run", "app:app", "--host", "0.0.0.0",
                  "--port", "8000", "--workers", "1"],
      "portMappings": [{"containerPort": 8000, "protocol": "tcp"}],
      "stopTimeout": 30,
      "environment": [
        {"name": "DARTER_ENV", "value": "prod"},
        {"name": "DARTER_LOG_FORMAT", "value": "json"},
        {"name": "PYTHONUNBUFFERED", "value": "1"}
      ],
      "secrets": [
        {"name": "DARTER_DB__URL",
         "valueFrom": "arn:aws:secretsmanager:<region>:<account>:secret:db-url"}
      ],
      "healthCheck": {
        "command": ["CMD-SHELL",
          "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)\" || exit 1"],
        "interval": 30, "timeout": 5, "retries": 3, "startPeriod": 10
      },
      "logConfiguration": {
        "logDriver": "awslogs",
        "options": {
          "awslogs-group": "/ecs/my-darter-app",
          "awslogs-region": "<region>",
          "awslogs-stream-prefix": "app"
        }
      }
    }
  ]
}
```

Target group (the other half): protocol HTTP, port 8000, health
check path `/readyz`, `deregistration_delay` 15s, ALB idle timeout
60s (default) with Darter `idle_timeout=65`. Service: deployment
`minimumHealthyPercent` 100 / `maximumPercent` 200 for zero-downtime
rolls, and a deployment circuit breaker with rollback so a bad image
does not churn tasks forever.

## Graviton (arm64) caveat

Fargate arm64 tasks (`"cpuArchitecture": "ARM64"`) need a
linux/aarch64 build of the `darter._core` wheel in an arm64 image —
an x86_64 wheel will not load, and Darter then silently falls back
to the pure-Python engine (same API, slower; check
`app.has_rust_core()` at startup and log it). The release workflow
matrix includes linux aarch64 (see `release.yml.to-add` in the repo
root until it moves to `.github/workflows/`), but that wheel is
**unverified until the first PyPI release actually builds and
publishes it**. Until then: run X86_64 tasks for the Rust core, or
build the wheel from source in your arm64 image
([Docker](docker.md#building-darter-from-source-maturin)) and verify
`has_rust_core()` in the deployed task. The published wheel is
manylinux (glibc): Debian-slim-based images get the Rust core;
Alpine/musl gets the Python engine.
