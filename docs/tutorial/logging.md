# Logging

Structured logging is built in: JSON lines on stdout, an event name plus
fields, and request context that follows your code through handlers,
dependency injection and background tasks. No `logging.basicConfig`
archaeology, no per-request sync stdout cost on the hot path (records go
through a bounded queue to a writer thread; if stdout wedges, records
drop instead of stalling handlers).

!!! tip "What this means"
    Log `app.logger.info("charged", amount=9)` and you get one JSON line
    carrying the event, the fields, and — inside a request — the
    `request_id`, `method` and `path` automatically. Grep by
    `request_id` and you reconstruct the whole request, background tasks
    included.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Log something? | `app.logger.info("event_name", key=value)` — event name first, data as fields |
| Debug locally with readable logs? | `DARTER_LOG_FORMAT=pretty DARTER_LOG_LEVEL=debug python app.py` |
| See one line per request (method/path/status/duration)? | Opt in: `App(access_log=True)`, or sampled `access_log=0.1` in prod. Off by default |
| Follow one request through handler + background task? | Every line carries the same `request_id`; grep/filter on it |
| Attach `user_id` to every line of a request? | `app.logger.bind_context(user_id=...)` once, early in the handler |
| Turn up logging for one noisy module only? | `DARTER_LOG_LEVEL=info,my.module=debug` (per-module levels) |
| Capture logs in a test? | `App(log_sink=records.append)` and assert on the dicts |
| My library logs via stdlib `logging` — unify? | `from darter.logs import get_logger, stdlib_handler` — [stdlib bridge](#stdlib-integration) |

**Debugging recipe.** Something's wrong in dev: run with
`DARTER_LOG_FORMAT=pretty DARTER_LOG_LEVEL=debug DARTER_ACCESS_LOG=1`,
reproduce, then find the `request_id` on the access line and grep the whole
output for it — handler, DI, spawned background work, and the error line
all share it. In production keep JSON + `info` + sampled access log, and
debug by `request_id` in your log pipeline instead of raising the global
level.

## Basic example

```python
import darter

app = darter.App()  # JSON, INFO, stdout — zero config

@app.get("/charge/{user_id}")
async def charge(user_id: int):
    app.logger.info("charged", user_id=user_id, amount=9)
    return {"ok": True}
```

```json
{"ts": "2026-12-23T22:30:15.123Z", "level": "info", "logger": "darter", "event": "charged", "request_id": "a1b2c3d4e5f6", "method": "GET", "path": "/charge/42", "user_id": 42, "amount": 9}
```

Levels: `app.logger.debug/info/warning/error/critical(event, **fields)`.
The first argument is a stable **event name**, not a sentence — put the
variable parts in fields so log queries stay simple. Fields must be
JSON-serialisable (non-serialisable values are stringified, never fatal:
logging never kills a request).

## Request context: `bind_context` and `logger.context`

The framework binds `request_id`/`method`/`path` at dispatch. Add your
own fields once and every later line in the same request flow carries
them:

```python
@app.get("/who/{name}")
async def who(name: str):
    app.logger.bind_context(user=name)     # for the rest of this request
    app.logger.info("handler")             # carries user= + request_id=
    return {"name": name}
```

For a scoped block instead of the rest of the request:

```python
with app.logger.context(user_id=42):
    app.logger.info("charged", amount=9)   # carries user_id=42
app.logger.info("after")                   # does not
```

Context is isolated between concurrent requests (it rides `contextvars`,
reset fresh per request — sync-drive handlers reuse threads, so a
previous request's fields never leak into the next).

```mermaid
flowchart LR
    R[Request arrives] --> B["framework binds<br/>request_id, method, path"]
    B --> H[Handler logs]
    B --> D[DI factories log]
    B --> S[app.spawn background logs]
    H --> L[JSON lines, same request_id]
    D --> L
    S --> L
```

Jargon, once: *structured* logging means each line is data (JSON with named
fields), not a sentence — so "show me every `charged` event over 100 for
user 42" is a filter, not a regex. The `request_id` is the join key that
ties one request's lines together.

### Propagation into `app.spawn`

Background tasks spawned inside a request inherit its context, on both
engines:

```python
@app.get("/who/{name}")
async def who(name: str):
    app.logger.bind_context(user=name)

    async def background():
        app.logger.info("background")      # same request_id + user

    app.spawn(background())
    return {"name": name}
```

This is explicit, not magic: on the Rust engine there is no running
Python loop in the handler thread, so `spawn` snapshots the context and
re-installs it in the background loop. Plain `asyncio.create_task` inside
a handler also inherits context (standard `contextvars` semantics), but
prefer `app.spawn` — it logs failures as `background_task_failed` instead
of letting them vanish.

### Child loggers with `bind`

`logger.bind(**fields)` returns a new logger with fields attached to
every line *it* emits (as opposed to context, which attaches to every
line in the flow):

```python
log = app.logger.bind(service="billing")
log.info("charged", amount=9)   # service=billing on this logger's lines
```

## Format: JSON or pretty

```python
app = darter.App(log_format="pretty")   # human-readable, for local dev
# or: DARTER_LOG_FORMAT=pretty python app.py
```

```text
2026-12-23T22:30:15.123Z INFO    darter charged request_id=a1b2… user_id=42 amount=9
```

JSON is the default and the right choice anywhere a log pipeline ingests
stdout. `log_format` accepts `"json"` or `"pretty"`; anything else falls
back to JSON. Switch at runtime with `app.logger.set_format("pretty")`.

To capture records yourself (tests, custom shipping), pass a sink —
it receives each record as a `dict`:

```python
records: list[dict] = []
app = darter.App(log_sink=records.append, log_level="debug")
app.logger.info("example_ready", hint="try /ws/demo")
assert records[0]["event"] == "example_ready"
```

## Levels, per module

Global level via argument, config key, or environment:

```python
app = darter.App(log_level="debug")
```

```bash
DARTER_LOG_LEVEL=debug python app.py
# Per-module: root at info, darter internals at debug, one noisy module quiet
DARTER_LOG_LEVEL=info,darter=debug,my.module=warning python app.py
```

Per-module rules match by longest dotted prefix (`my.module` also covers
`my.module.sub`). Programmatically:

```python
app.logger.set_level("debug")                    # root
app.logger.set_level("warning", module="my.module")
```

!!! warning "Level precedence quirk"
    `DARTER_LOG_LEVEL` beats the `App(log_level=...)` argument, but a
    `log_level` key in your [config file](config.md) is applied
    afterwards — only when the argument is `None` — and overwrites the
    env value. Pick **one** place to set it. (Per-module env rules are
    only picked up when no custom `log_sink` is passed.)

## Access log (off by default, sampled)

A line per request is expensive, so it is opt-in:

```python
app = darter.App(access_log=True)    # every dispatched HTTP request
app = darter.App(access_log=0.1)     # deterministic 1-in-10 sampling
# or DARTER_ACCESS_LOG=1 / =0.1, or the access_log config key
```

Precedence: argument > `DARTER_ACCESS_LOG` env > config key > off.
Access records are `event="request"` with `method`, `path`, `status`,
`duration_ms` and the request's `request_id` — the same id your handler
lines carry, so you can join them. Static routes, 404/405s and websocket
connections never produce an access line. Benchmarks in this repo run
with the access log off everywhere; keep it that way when comparing.

## Environment / config summary

| Knob | Argument | Environment | Config key |
|---|---|---|---|
| Level (incl. per-module) | `App(log_level="debug")` | `DARTER_LOG_LEVEL` | `log_level` |
| Format | `App(log_format="pretty")` | `DARTER_LOG_FORMAT` | — |
| Access log | `App(access_log=True\|0.1)` | `DARTER_ACCESS_LOG` | `access_log` |
| Sink | `App(log_sink=callable)` | — | — |

See [Config & environments](config.md) for env-wise config files
(`config/{env}.toml`, `DARTER_ENV`) — e.g. `pretty` + `debug` in
`dev.toml`, JSON + `info` + sampled access log in `prod.toml`.

## Stdlib integration

Libraries that log through stdlib `logging` can join the same stream
(same format, same request context):

```python
import logging
from darter.logs import get_logger, stdlib_handler

log = get_logger("my.module")       # stdlib logger, pre-wired; idempotent
log.info("hello %s", "world")       # darter-formatted, context attached

logging.getLogger().addHandler(stdlib_handler())   # or attach anywhere
```

`get_logger(name)` does not stack handlers on repeat calls and stops
propagation for that logger. Exception info (`exc_info`) is included as
an `exc` field. Note the stdlib bridge formats the message eagerly
(`record.getMessage()`), so keep `%`-args cheap.

## Common mistakes

- **Sentence events.** `logger.info(f"user {uid} charged {amt}")` defeats
  querying. Use `logger.info("charged", user_id=uid, amount=amt)`.
- **Assuming the access log is on.** It is off by default; opt in (and
  sample in production).
- **Setting the level in three places.** Argument, env and config
  interact (see the precedence warning) — choose one.
- **Logging secrets as fields.** Fields go to stdout verbatim; tokens,
  passwords and full bodies do not belong in log lines.
- **Expecting context in threads you start yourself.** Context follows
  `contextvars`: `app.spawn` and `asyncio` tasks inherit it; a raw
  `threading.Thread` or `run_blocking` worker does not unless you pass
  the values explicitly.
- **Blocking on stdout.** You can't — the sink is queue-backed and drops
  under pressure by design. If you need guaranteed delivery, ship logs
  from stdout with your platform's agent, don't log synchronously.
