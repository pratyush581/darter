# Security policy

Darter is an alpha (v0.1) web framework. We take security reports
seriously and would rather hear about a problem privately than read
about it in a public issue.

## Reporting a vulnerability

**Do not open a public issue for a security problem.**

Report privately via GitHub's private vulnerability reporting:
<https://github.com/pratyush581/darter/security/advisories/new>

Please include:

- What the issue is and where (file/endpoint/engine — Rust core or
  Python fallback; both are in scope).
- A minimal reproduction: the smallest app + request that triggers it.
- Impact as you see it (what an attacker gains, what preconditions are
  needed).
- The version/commit and Python version you tested.

## What to expect

- Acknowledgement on a best-effort basis — this is a small open-source
  project with no commercial support or SLA (see the README's support
  policy).
- We will confirm the issue, work on a fix, and coordinate disclosure
  with you. Please give us a reasonable window to ship a fix before
  publishing details; we will credit reporters in the changelog/release
  notes unless you prefer otherwise.
- If a report turns out not to be a vulnerability, we will say why.

## Supported versions

| Version | Supported |
|---|---|
| `0.1.x` (current alpha) | ✅ security fixes land here |
| `< 0.1` / unreleased snapshots | ❌ upgrade to current `main`/release |

While Darter is `0.x`, security fixes may ride along with breaking API
changes in a minor release; the changelog calls both out explicitly.
There are no long-term-support branches yet.

## Scope notes (known, documented limits — not vulnerabilities)

These are stated plainly in `docs/status.md` and the docs; reports
about them are welcome as feature requests, but they are known limits,
not undisclosed flaws:

- No TLS/HTTP2 yet — terminate TLS at a reverse proxy.
- Sessions are in-memory per worker; no durable/cross-worker backend.
- OpenAPI docs (`/docs`, `/openapi.json`) are unauthenticated by
  default — disable (`docs=False`), move, or gate them at your proxy if
  your API surface is sensitive.
- Security *schemes* document authentication in OpenAPI; enforcement is
  application code (`Depends`/middleware). Declaring a scheme does not
  by itself reject unauthenticated requests.
- `debug=True` re-raises unhandled exceptions — never ship it.
- `X-Forwarded-Prefix` is deliberately ignored for prefix mounting;
  the prefix is operator configuration, not request data.

## Hardening checklist for deployments

See the battle-ready checklist in
[`docs/tutorial/battle-ready.md`](docs/tutorial/battle-ready.md):
explicit CORS origins (never `*` with credentials), problem details on,
tight `max_body`, request timeouts, readiness checks, secrets via
environment overrides only, and logs that never contain tokens.
