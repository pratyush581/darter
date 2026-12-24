# Auth: OAuth2/JWT, API keys, sessions

Authentication answers "who are you?"; scopes answer "what may you
do?". Darter ships both in `darter.auth`, with no new required
dependencies: HS256 tokens, API keys, signed session cookies and CSRF
are stdlib-only, and RS256/ES256 (the usual identity-provider setup)
use the optional `cryptography` package (`pip install cryptography`).

| You are building | Use |
|---|---|
| API called by browsers/apps with user login (Auth0, Keycloak, Cognito, Okta…) | **OAuth2 + JWT** below |
| Machine-to-machine API, partners, webhooks | **API keys** (or OAuth2 client-credentials) |
| Two credentials must both be present (key + tenant token) | **Multiple header tokens** |
| Server-rendered site with login form + cookies | **Session cookie + CSRF** |
| Internal service-to-service tokens you mint yourself | HS256 `JWTVerifier` (see runnable example) |

Status codes, once: **401** = no/invalid/expired credential ("who are
you?"), **403** = authenticated but missing a scope ("I know you, and
no"), **503** = the identity provider's signing keys are unreachable
and no usable cache remains. All are RFC 7807 problem details; 401/403
carry a `WWW-Authenticate` header.

## OAuth2 + JWT (the production default)

Your identity provider (IdP) runs the login dance and issues JWT
access tokens. Darter verifies them against the IdP's public keys
(JWKS) and documents the flows so Swagger UI's **Authorize** button
works — authorization-code with PKCE for humans, client-credentials
for machines.

```python
import darter
from darter.auth import JWTVerifier, OAuth2Config, require_scopes

oauth = OAuth2Config(
    issuer="https://tenant.auth0.com",
    audience="https://api.example.com",          # your API identifier
    authorization_url="https://tenant.auth0.com/authorize",
    token_url="https://tenant.auth0.com/oauth/token",
    jwks_url="https://tenant.auth0.com/.well-known/jwks.json",
    scopes={"read:items": "Read items", "write:items": "Write items"},
    client_id="your-swagger-client-id",          # Authorize prefill
)
verifier = JWTVerifier(oauth)                    # RS256/ES256 via JWKS

app = darter.App(title="Items API")
app.add_security_scheme("oauth2", oauth.security_scheme(verifier))

@app.get("/items", security=[{"oauth2": ["read:items"]}])
async def list_items(request):
    user = request.state["auth"]                 # darter.auth.User
    return {"sub": user.sub, "scopes": sorted(user.scopes)}

@app.post("/items", security=[{"oauth2": ["write:items"]}])
async def create_item(user=darter.Depends(require_scopes("write:items"))):
    return {"created_by": user.sub}
```

URLs left out are derived from `issuer` in the Auth0 layout above;
providers differ (Keycloak uses `/protocol/openid-connect/…`), so pass
them explicitly. In Swagger UI (`/docs`), Authorize redirects to
`authorization_url`, exchanges the code at `token_url`, and then sends
`Authorization: Bearer …` on try-it-out calls. PKCE (S256) is a
Swagger UI switch, not an OpenAPI field: `oauth.swagger_init_oauth()`
returns the `initOAuth` config that turns it on — register
`https://your-host/docs/oauth2-redirect` (and the localhost variant
for dev) as an allowed callback in the IdP. Client-credentials tokens
skip the browser entirely: your service POSTs to `token_url` and uses
the returned JWT the same way.

What verification checks, in order: token size/shape and `exp`/`nbf`
window first (the cheap reject a Rust kernel can do before waking
Python — expired garbage never pays for crypto), then `alg` against an
allowlist (`none` and HS-vs-RS confusion are rejected before any key
is touched), `iss`, `aud`, the signature, and finally scopes.
`scope`/`scp`/`permissions` claims all count as scopes.

### JWKS caching and key rotation

Keys are cached per worker for `ttl` seconds (default 1h). When the
IdP rotates keys, the first token with the new `kid` triggers one
refetch; further unknown-`kid` refetches are rate-limited (default
one per 30s) so forged tokens can't amplify into JWKS fetches. If a
refetch fails, cached keys keep serving stale for up to `max_stale`
(default 24h); past that you get 503, never a misleading 401.
Concurrent refreshes single-flight. Tests can inject
`JWKSClient(fetcher=…)` / `JWTVerifier(jwks_fetcher=…)` and a fake
`clock=` — no network needed.

## Runnable example (HS256, no IdP needed)

This complete app runs as-is and is the shape of the OAuth2 version
with a shared secret instead of JWKS. Good for internal services and
for learning; user-facing tokens should come from an IdP.

```python
import os
import darter
from darter.auth import JWTVerifier, require_scopes, sign_hs256

SECRET = os.environ.get("DARTER_AUTH_SECRET", "dev-only-secret-change-me-0123456789")
verifier = JWTVerifier(issuer="https://issuer.example",
                       audience="https://api.example",
                       hs256_secret=SECRET)
app = darter.App(title="Items API")
app.add_middleware(verifier.middleware(exclude_paths=("/healthz",)))

@app.get("/healthz")
async def healthz():
    return {"ok": True}

@app.get("/items")
async def list_items(request):
    return {"sub": request.state["auth"].sub}

@app.post("/items")
async def create_item(user=darter.Depends(require_scopes("write:items"))):
    return {"created_by": user.sub}

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
```

Mint a dev token with
`sign_hs256({"sub": "u1", "iss": "https://issuer.example", "aud": "https://api.example", "exp": <unix time>, "scope": "read:items write:items"}, SECRET)`
and call `curl -H "Authorization: Bearer <token>" localhost:8000/items`.
No token → 401; token without `write:items` on POST → 403 with
`missing_scopes` in the problem body. HS256 secrets must be ≥32 bytes;
rotation is `hs256_secret={"2026-01": old, "2026-02": new}` with the
`kid` set when signing.

## API keys

Keys are generated with 256 bits of entropy and stored only as
SHA-256 hashes. Several active keys may share one `key_id`, which is
what makes rotation zero-downtime: generate the new key, deploy it to
the client, revoke the old.

```python
from darter.auth import ApiKeyStore

keys = ApiKeyStore()
raw = keys.generate("billing-service", scopes=("read", "write"))
print(raw)  # shown once — hand it to the client, store only the hash
app.add_security_scheme("api_key", keys.security_scheme())  # X-API-Key

@app.get("/data", security="api_key")
async def data(request):
    return {"caller": request.state["auth"].sub}
```

Persist `hash_api_key(raw)` + scopes/expiry in your database and
reload with `keys.add("billing-service", key_hash=…, scopes=…)` at
startup. The store is bounded (`max_keys`, expired/disabled evicted
first) and per worker: seed every worker with the same records.
`keys.revoke("billing-service", raw_key=old)` kills one key;
`keys.revoke("billing-service")` kills all of them. Never use a
human-chosen password as an API key — fast hashing is only safe
because generated keys are unguessable.

## Multiple required header tokens

Declare 1+ headers; **all** must pass (e.g. API key + tenant token).
The merged user's scopes are the *intersection* — a caller is only as
privileged as its weakest credential.

```python
from darter.auth import HeaderToken, MultiHeaderAuth

auth = MultiHeaderAuth([
    HeaderToken("X-API-Key", keys),                    # ApiKeyStore
    HeaderToken("X-Tenant-Token", check_tenant_token), # callable -> User/None
])

@app.get("/tenant-data")
async def tenant_data(user=darter.Depends(auth.dependency("read"))):
    return {"sub": user.sub, "scopes": sorted(user.scopes)}
```

A missing/invalid header is a 401 naming the header (never its value).
`auth.security_schemes()` returns one OpenAPI apiKey scheme per header
for documentation; enforce with the dependency or
`auth.middleware()` as above.

## Session cookie + CSRF

For browser sites: a signed (HMAC-SHA256), expiring cookie — no
server-side session store, so any worker verifies any session.
Cookies are `HttpOnly; Secure; SameSite=Lax` by default
(`secure=False` only for local http dev).

```python
from darter import Response
from darter.auth import SessionAuth

sessions = SessionAuth([os.environ["SESSION_SECRET"]])  # >=32 bytes

@app.post("/login")
async def login(request):
    user = await check_password(request)      # your code
    response = Response.json({"ok": True})
    sessions.issue(response, user.id, scopes=("read",))
    return response

@app.post("/transfer")
async def transfer(user=darter.Depends(sessions.dependency("read", csrf=True))):
    return {"sub": user.sub}
```

`issue` also sets a readable `darter_csrf` cookie. Unsafe methods
(POST/PUT/PATCH/DELETE) with `csrf=True` must echo it in the
`X-CSRF-Token` header (double-submit). The token is bound to the
session id by HMAC, so an attacker who can plant cookies still can't
forge a matching pair. Secret rotation: prepend the new secret —
`sessions = SessionAuth([new, old])` — deploy, then drop `old`.
Honest limit: stateless sessions can't be revoked before expiry; keep
`max_age` modest (default 14 days) or add your own denylist keyed by
`session.session_id`.

## Workers, Fargate, metrics

JWT and session verification are stateless: N SO_REUSEPORT workers or
ECS Fargate tasks behind an ALB need no sticky sessions and no shared
store; each worker's JWKS cache refreshes independently on its TTL,
which is correct and cheap. Terminate TLS at the ALB and keep
`Secure` cookies on. Every component exposes counters —
`verifier.metrics`, `keys.metrics`, `sessions.metrics`,
`jwks.metrics` (plain dicts; `metrics_snapshot()` copies) — log or
scrape them with whatever you already use. Watch
`jwt_rejected`, `jwks_fetch_error`/`jwks_stale_served`, and
`csrf_rejected` spikes.

## Checklist

- [ ] `audience` set to your API identifier; `issuer` exact.
- [ ] `pip install cryptography` wherever RS256/ES256 tokens verify.
- [ ] Secrets ≥32 bytes from your secret manager, never in code.
- [ ] Swagger callback URL registered in the IdP; PKCE on.
- [ ] Scopes on every non-public route; 401 vs 403 tested.
- [ ] API keys stored hashed; rotation rehearsed.
- [ ] Session `Secure` on in production; CSRF on unsafe methods.
