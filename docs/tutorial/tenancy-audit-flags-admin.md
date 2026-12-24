# Tenancy, audit, feature flags & admin

Four platform pieces that compose: resolve the **tenant** per request,
**audit** who did what, gate features with **flags**, and inspect it
all on a token-protected **admin** page. They live in submodules
(`darter.tenancy`, `darter.audit`, `darter.flags`, `darter.admin`) and
need no `App` changes — middleware and a handler factory.

## The whole stack, runnable

```python
import darter
from darter.admin import mount_admin
from darter.audit import AuditLog, AuditMiddleware
from darter.flags import Flags
from darter.tenancy import TenantMiddleware, current_tenant

app = darter.App(docs=False)
app.add_request_id()
tenancy = TenantMiddleware(
    tenants={"acme": {"plan": "pro"}, "globex": {"plan": "free"}},
    strategies=("header",), base_config={"plan": "free"},
    exempt_paths=("/admin", "/healthz"))
audit = AuditLog()
flags = Flags({"new_checkout": {"rollout": 0, "tenants": ["acme"]}},
              environ={})
app.add_middleware(tenancy)   # outer: reject unknown tenants early
app.middleware(tenancy)       # inner: re-bind tenant_id into log context
app.add_middleware(AuditMiddleware(audit))
mount_admin(app, token="change-me", providers={   # or DARTER_ADMIN_TOKEN
    "flags": flags.snapshot, "audit": audit.metrics,
    "tenancy": tenancy.metrics})

@app.post("/checkout")
@flags.guard("new_checkout")
async def checkout(request):
    return {"tenant": current_tenant().id,
            "plan": request.state["tenant_config"]["plan"]}
```

`POST /checkout` with `X-Tenant-ID: acme` returns
`{"tenant": "acme", "plan": "pro"}`; with `globex` the flag guard
answers 404 (feature hidden) and the attempt is audited as a failure;
with an unknown tenant, tenancy answers 404 before the handler runs.
`GET /admin?format=json` with the admin token shows routes, shedder,
connections, worker, and the three providers above. (This exact app
is executed in `tests/test_admin.py::test_full_platform_stack_docs_example`.)

Why register tenancy twice? Dispatch resets the structured-log context
after *outer* middleware, so outer-only registration would lose
`tenant_id` from handler log lines. The same instance registered inner
re-binds it (resolution is cached on the request, so this is cheap).
Inner-only also works — rejection then happens after security and
validation instead of before.

## Tenancy

Strategies, tried in order, first hit wins:

| Strategy | Source | Trust note |
|---|---|---|
| `header` | `X-Tenant-ID` (configurable) | Only behind a proxy/ALB that overwrites it, or internal traffic — clients can send anything |
| `subdomain` | `acme.example.com` (`base_domain="example.com"`) | Needs wildcard DNS + cert; host is client-supplied but routing/DNS constrains it |
| `path` | `/t/acme/orders` (`path_prefix="/t/"`) | Routes must include the prefix (`/t/{tenant}/orders`); routing precedes middleware, so it cannot be stripped |
| `jwt` | claim (`jwt_claim="tenant_id"`) | From a claims **dict** in `request.state["auth"]`/`["claims"]`, your `jwt_verifier(token) -> claims dict`, or — explicit `allow_unverified_jwt=True` only — the raw payload (forgeable; for gateways that verified upstream). **Trap:** `darter.auth` stores a `User` object, not a dict, so the state path does not see it — use `jwt_verifier=` returning `(await verifier.verify(tok)).claims`, or copy `user.claims` into `request.state["claims"]` in middleware after auth (tenancy then runs after auth, not outer-first) |

Unknown/missing tenants: `on_unknown` / `on_missing` each accept
`"reject"` (default, 404 so existence is not leaked;
`reject_status=` to change), `"allow"` (ad-hoc tenant, empty overlay),
`"default"` (fall back to `default_tenant`), `"anonymous"` (no tenant;
`require_tenant()` raises 400). `tenants=None` means no registry —
any well-formed id (`[a-z0-9][a-z0-9_-]{0,63}`) is accepted.

The tenant is available as `current_tenant()` (contextvar, isolated
between concurrent requests), `request.state["tenant" | "tenant_id" |
"tenant_config"]`, and `tenant_id` on every structured log line.
`require_tenant(allowed=[...])` returns it or raises 400/403.
Per-tenant config is `base_config` deep-merged under the tenant's dict
(nested dicts merge, lists/scalars replace, inputs never mutated) —
read it via `request.state["tenant_config"]` or `tenant_config()`.
For background jobs/scripts, `with tenant_context("acme"): ...` binds
the same contextvars + log field and restores them on exit.
`exempt_paths` skips resolution (health checks, admin). `echo_header=True`
returns the tenant id on the response. `tenancy.metrics()` gives
per-process resolved/rejected/anonymous counts by strategy.

## Audit

```python
from darter.audit import AuditLog, AuditMiddleware, JsonlSink, MemorySink

audit = AuditLog(sinks=[MemorySink(maxlen=1000),
                        JsonlSink("/var/log/app/audit.jsonl")])
app.add_middleware(AuditMiddleware(audit))  # outer: sees error responses

audit.record(actor="u42", action="invoice.refund",
             resource="invoice:9", outcome="success",
             metadata={"amount": 10})   # tenant/request ids auto-filled
audit.query(tenant_id="acme", outcome="failure", limit=50)  # newest first
```

Every event carries actor/action/resource/tenant_id/request_id/outcome
plus timestamp, id, status, duration, and bounded metadata. Redaction
is unconditional and recursive: password/secret/token/api-key/
authorization/cookie/credential/private/session/signature keys become
`"***"`, and `Bearer ...`/JWT-looking strings are masked anywhere.
Metadata is capped (depth, keys, list length, string length) so one
event cannot blow up a sink.

Sinks: `MemorySink` (bounded ring, evictions counted, the queryable
one), `JsonlSink` (append-only, single-generation rotation at
`max_bytes`, optional `fsync`), `CallbackSink(fn)` (sync or async —
e.g. JSON to stdout for CloudWatch, or a queue `put`). Sink failures
never kill a request by default (counted in `audit.metrics()`);
`fail_closed=True` re-raises when losing a record must fail the
operation.

`AuditMiddleware` auto-audits mutating methods (POST/PUT/PATCH/DELETE;
`audit_reads=True` adds GET/HEAD): action `"POST /orders"`, resource =
path, outcome success/failure/denied/error from status or exception,
actor from `request.state["auth"|"user"|"actor"]` or your
`actor_resolver`. **With `darter.auth`, pass
`actor_resolver=lambda r: r.state["auth"].sub`** — otherwise the actor
becomes the full `User` repr, claims and email included. It deliberately never reads request bodies. Use
`exclude_paths`/`include_paths` to scope it.

## Feature flags

```python
from darter.flags import Flags

flags = Flags({
    "new_checkout": {"rollout": 25, "tenants": ["acme"]},
    "beta_search": True,
    "old_report": {"enabled": False},
})
flags.is_enabled("new_checkout", user="u42")  # tenant from contextvar
```

Definitions: bool, percent number, or dict (`enabled`, `rollout`,
`tenants`/`users` allowlists, `deny_tenants`/`deny_users`, `killed`).
Resolution: global kill > per-flag kill > deny lists > allow lists >
`enabled=False` > rollout bucket > on. Unknown flags are off.
Rollout is `sha256("flag:subject")` bucketed — subject is user else
tenant — so the same subject gets the same answer on every worker and
restart, and raising the percent only adds subjects. A partial rollout
with no subject is off.

Env overrides win: `DARTER_FLAG_NEW_CHECKOUT=off|on|50%|kill` (or a
JSON object). `flags.reload()` re-reads env plus an optional `source`
(JSON file path or callable) and swaps atomically; a bad definition
keeps the old set and raises. `flags.kill()`/`unkill()` is the
in-process global kill switch. `@flags.guard("beta_search")` on a
handler answers 404 while off — **with `darter.auth`, pass
`user_resolver=lambda r: r.state["auth"].sub`**, otherwise user
allowlists/rollout silently evaluate with no user; `flags.require(name)` does the same
inline. `flags.snapshot()`/`flags.metrics()` feed the admin page;
evaluation counters are keyed by defined flags only (unknown names
aggregate), so they cannot grow unboundedly.

## Admin page

```python
from darter.admin import mount_admin, make_admin_handler

mount_admin(app, path="/admin", providers={"flags": flags.snapshot})
# token from DARTER_ADMIN_TOKEN, or token=... ; handler = make_admin_handler(...)
```

Deny by default: no token configured, or a wrong/missing token, gets
a 404 — the page does not confirm it exists. Tokens are accepted via
`Authorization: Bearer` or `X-Admin-Token` only (never the query
string), compared in constant time, with per-IP failure lockout (429).
`allow_unauthenticated=True` is for local dev only. HTML for browsers,
JSON for `?format=json` / `Accept: application/json`. Sections come
from injectable providers (`routes`, `workers`, `connections`,
`shedder`, `metrics` default from the app; add your own) — sync or
async, output redacted and size-bounded, a raising provider renders
as `{"error": "<Type>"}` with no message. Responses are `no-store`
with a restrictive CSP. It is read-only: nothing here mutates state.

## Production: workers, ECS, bounds

- **Per-process state.** Workers are shared-nothing, so registries,
  flag definitions, audit rings, and all metrics are per worker/task.
  Aggregate metrics in your pipeline; the admin page shows whichever
  task answered (its `workers` section says so, with pid).
- **Flags on ECS:** ship definitions in the task-definition env/config
  and roll the service to change them — `reload()`/`kill()` only affect
  the process that received the call. `DARTER_FLAG_X=kill` + redeploy
  is the durable kill switch.
- **Audit on ECS:** prefer `CallbackSink` writing JSON to stdout
  (CloudWatch, one stream per task) or a queue to your SIEM.
  `JsonlSink` on EFS needs one file per worker (`audit-{pid}.jsonl`) —
  many processes appending to one file can interleave long lines.
  `MemorySink` is for tests/admin, not the record of truth.
- **Tenancy on ECS/ALB:** subdomain needs a wildcard ACM cert + Route 53
  alias; header needs the ALB/gateway to overwrite `X-Tenant-ID` so
  clients cannot spoof another tenant.
- **Admin on ECS:** inject the token from Secrets Manager, put an
  internal ALB/security-group restriction in front as well, rotate by
  updating the secret and rolling the service (the token is read when
  the handler is built).
- **Bounded by construction:** tenant registry cap (`max_tenants`),
  flag cap (`max_flags`), audit ring/rotation/metadata caps, admin
  section/output caps and failure-tracker cap. Nothing here grows with
  attacker-chosen names.
