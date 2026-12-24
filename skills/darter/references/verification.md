# End-to-end verification

Verdict comes from tool output. Every check below produces an artifact
(command output, diff, report) quoted in the migration ledger.

## Per route-group checkpoint

1. **Tests:** adapted old tests + new tests green:
   `python -m pytest -q` (quote counts). Use `darter.testing.TestClient`
   (real sockets) and `app.override(...)` for DI swaps.
2. **OpenAPI diff:** fetch darter `/openapi.json`, diff against
   `openapi-before.json` for the group: paths, methods, parameters,
   request/response schemas, status codes, security schemes. Every diff
   line is either fixed or a signed decision row.
3. **Contract tests:** replay golden request/response pairs; compare
   status, body (semantic JSON equality), and load-bearing headers.
   Include error cases: 400/401/403/404/405/413/415/422/429 as applicable.
4. **Auth negatives:** no token → 401, bad token → 401, wrong scope →
   403, expired token → 401. Swagger Authorize flow clicked through once
   (OAuth2 redirect completes, token applied).
5. **Realtime/files smoke:** websocket connect/send/receive/close
   (3-tuple), room broadcast, `ws.gate` round-trip if used; SSE first
   event + Last-Event-ID resume; upload at limit, over limit (413),
   wrong type (415); download range request if used.
6. **Engine check:** `app.has_rust_core()` printed; if False, the reason
   (platform/wheel) is a ledger row, not a surprise.

## Pre-cutover

- **Load smoke:** fixed-rate run at expected peak (e.g. `hey`/`wrk`/
  `oha`) against darter and, same method, the old app: rps, p50/p99,
  error rate, RSS. Same box, same client, numbers quoted with method.
  Darter claims must name workers and engine.
- **Soak spot-check:** sustained mixed traffic + slow clients; RSS/fd
  counts before/after; no leak, shedder returns 503 + Retry-After past
  admission instead of collapsing.
- **Shutdown:** SIGTERM under load → readiness flips 503, in-flight
  completes, process exits inside orchestrator stop timeout.
- **Config:** boot with prod env file + `DARTER_*` overrides; boot with
  missing env file fails loudly (expected).
- **Rollback rehearsal:** flip proxy to old app, smoke, flip back.
  Record the exact commands and timings in the ledger.

## Done definition

Migration done = ledger rows 100% `verified` with evidence links,
OpenAPI diff empty or fully decision-signed, contract + auth-negative
suites green, load smoke ≥ old app at same method, rollback rehearsed.
Anything else is reported as partial with the unverified rows named.
