"""Phase 5A auth: OAuth2/JWT+JWKS, API keys, multi-header, sessions.

No network: JWKS fetchers are injected fakes, clocks are fakes.
RS256/ES256 round-trips run only when the optional ``cryptography``
package is installed; without it the clear-error path is asserted.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

import pytest

import darter
from darter.auth import (
    ApiKeyStore,
    AuthConfigError,
    HeaderToken,
    JWKSClient,
    JWTVerifier,
    MultiHeaderAuth,
    OAuth2Config,
    SessionAuth,
    User,
    hash_api_key,
    pkce_pair,
    precheck_jwt,
    require_scopes,
    sign_hs256,
)
from darter.errors import Forbidden, ServiceUnavailable, Unauthorized
from darter.http import Headers, Request, Response
from darter.testing import TestClient

SECRET = "s" * 40
ISSUER = "https://tenant.example.com"
AUDIENCE = "https://api.example.com"


class Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def claims(clock: Clock, **overrides):
    base = {"sub": "user-1", "iss": ISSUER, "aud": AUDIENCE,
            "exp": clock.now + 600, "iat": clock.now - 10,
            "scope": "read:items write:items", "email": "u@example.com"}
    base.update(overrides)
    return base


def hs_verifier(clock: Clock, **kwargs) -> JWTVerifier:
    return JWTVerifier(issuer=ISSUER, audience=AUDIENCE,
                       hs256_secret=SECRET, clock=clock, **kwargs)


def make_request(method="GET", path="/", headers=None, cookies=None):
    hdrs = Headers(list((headers or {}).items()))
    if cookies:
        hdrs.add("cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    return Request(method, path, "HTTP/1.1", hdrs)


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# ---------------------------------------------------------------- OAuth2

def test_oauth2_flows_and_derived_urls() -> None:
    oauth = OAuth2Config(issuer=ISSUER + "/", audience=AUDIENCE,
                         scopes={"read": "Read", "write": "Write"})
    assert oauth.issuer == ISSUER
    flows = oauth.flows_dict()
    assert flows["authorizationCode"] == {
        "authorizationUrl": f"{ISSUER}/authorize",
        "tokenUrl": f"{ISSUER}/oauth/token",
        "scopes": {"read": "Read", "write": "Write"}}
    assert flows["clientCredentials"] == {
        "tokenUrl": f"{ISSUER}/oauth/token",
        "scopes": {"read": "Read", "write": "Write"}}
    scheme = oauth.security_scheme()
    assert scheme.to_openapi() == {"type": "oauth2", "flows": flows}
    init = oauth.swagger_init_oauth("client-123")
    assert init["usePkceWithAuthorizationCodeGrant"] is True
    assert init["clientId"] == "client-123"


def test_oauth2_explicit_urls_single_flow_and_https_guard() -> None:
    oauth = OAuth2Config(
        issuer="https://idp.example/realms/app", audience=AUDIENCE,
        authorization_url="https://idp.example/realms/app/protocol/openid-connect/auth",
        token_url="https://idp.example/realms/app/protocol/openid-connect/token",
        jwks_url="https://idp.example/realms/app/protocol/openid-connect/certs",
        flows=("authorization_code",))
    assert list(oauth.flows_dict()) == ["authorizationCode"]
    with pytest.raises(AuthConfigError):
        OAuth2Config(issuer="http://tenant.example.com")
    OAuth2Config(issuer="http://localhost:8080")  # loopback dev ok
    with pytest.raises(AuthConfigError):
        OAuth2Config(issuer=ISSUER, flows=("password",))


def test_pkce_and_authorization_url() -> None:
    verifier, challenge = pkce_pair()
    assert challenge == b64(hashlib.sha256(verifier.encode()).digest())
    oauth = OAuth2Config(issuer=ISSUER, audience=AUDIENCE,
                         scopes={"read": "Read"}, client_id="cid")
    url = oauth.authorization_url_for(
        redirect_uri="https://app.example/callback", state="xyz",
        code_challenge=challenge, nonce="n1")
    assert url.startswith(f"{ISSUER}/authorize?")
    for fragment in ("response_type=code", "client_id=cid", "state=xyz",
                     "code_challenge_method=S256", f"code_challenge={challenge}",
                     "nonce=n1"):
        assert fragment in url


# ------------------------------------------------------------------- JWT

async def test_hs256_verify_user_and_scopes() -> None:
    clock = Clock()
    user = await hs_verifier(clock).verify(
        sign_hs256(claims(clock), SECRET))
    assert isinstance(user, User) and bool(user)
    assert user.sub == "user-1" and user.email == "u@example.com"
    assert user.has_scopes("read:items")
    assert user.missing_scopes(["admin"]) == ["admin"]


async def test_jwt_rejections() -> None:
    clock = Clock()
    verifier = hs_verifier(clock)
    good = sign_hs256(claims(clock), SECRET)
    cases = [
        sign_hs256(claims(clock, exp=clock.now - 3600), SECRET),   # expired
        sign_hs256(claims(clock, nbf=clock.now + 3600), SECRET),   # nbf
        sign_hs256(claims(clock, iss="https://evil.example"), SECRET),
        sign_hs256(claims(clock, aud="https://other.example"), SECRET),
        sign_hs256(claims(clock), "x" * 40),                       # bad sig
        sign_hs256(claims(clock, sub=""), SECRET),                 # no sub
        "not-a-jwt",
        "",
        good + "x" * 9000,                                         # oversized
    ]
    for token in cases:
        with pytest.raises(Unauthorized):
            await verifier.verify(token)
    # aud as list containing ours passes
    user = await verifier.verify(
        sign_hs256(claims(clock, aud=["x", AUDIENCE]), SECRET))
    assert user.sub == "user-1"
    assert verifier.metrics["jwt_rejected"] == len(cases)
    assert verifier.metrics["jwt_verified"] == 1


async def test_jwt_alg_none_and_confusion_rejected_pre_crypto() -> None:
    clock = Clock()
    payload = b64(json.dumps(claims(clock)).encode())
    none_token = f"{b64(json.dumps({'alg': 'none'}).encode())}.{payload}."
    with pytest.raises(Unauthorized):
        await hs_verifier(clock).verify(none_token + "AAAA")
    # HS256 token presented to an RS256/JWKS verifier: rejected on alg
    # before any key lookup (fetcher must not be called).
    calls = []
    rs = JWTVerifier(issuer=ISSUER, audience=AUDIENCE, clock=clock,
                     jwks_fetcher=lambda url: calls.append(url) or {"keys": []})
    with pytest.raises(Unauthorized, match="unsupported alg"):
        await rs.verify(sign_hs256(claims(clock), SECRET))
    assert calls == []
    with pytest.raises(AuthConfigError):
        JWTVerifier(jwks={"keys": []}, algorithms=("HS256",))
    with pytest.raises(AuthConfigError):
        JWTVerifier(hs256_secret="short")
    with pytest.raises(AuthConfigError):
        JWTVerifier()


def test_precheck_fast_reject_expired_before_signature() -> None:
    clock = Clock()
    expired_bad_sig = sign_hs256(claims(clock, exp=clock.now - 3600),
                                 "x" * 40)
    with pytest.raises(Unauthorized, match="expired"):
        precheck_jwt(expired_bad_sig, algorithms=("HS256",), now=clock.now)
    checked = precheck_jwt(sign_hs256(claims(clock), SECRET, kid="k1"),
                           algorithms=("HS256",), now=clock.now)
    assert checked.alg == "HS256" and checked.kid == "k1"


async def test_jwt_required_scopes_403_problem() -> None:
    clock = Clock()
    verifier = hs_verifier(clock, required_scopes=("admin",))
    with pytest.raises(Forbidden) as caught:
        await verifier.verify(sign_hs256(claims(clock), SECRET))
    exc = caught.value
    assert exc.status == 403
    assert exc.extensions["missing_scopes"] == ["admin"]
    assert "insufficient_scope" in exc.headers["www-authenticate"]


async def test_require_scopes_guard() -> None:
    request = make_request()
    with pytest.raises(Unauthorized):
        await require_scopes("read")(request)
    request.state["auth"] = User(sub="u", scopes=frozenset({"read"}))
    assert (await require_scopes("read")(request)).sub == "u"
    with pytest.raises(Forbidden):
        await require_scopes("write")(request)


# ------------------------------------------------------------------ JWKS

def rsa_jwk(kid: str) -> dict:
    return {"kty": "RSA", "kid": kid, "use": "sig",
            "n": b64(b"\xc0" * 256), "e": b64((65537).to_bytes(3, "big"))}


def rs_token(clock: Clock, kid: str) -> str:
    header = b64(json.dumps({"alg": "RS256", "typ": "JWT",
                             "kid": kid}).encode())
    payload = b64(json.dumps(claims(clock)).encode())
    return f"{header}.{payload}.{b64(b'f' * 256)}"


async def test_jwks_cache_ttl_rotation_and_rate_limit() -> None:
    clock = Clock()
    documents = [{"keys": [rsa_jwk("k1")]},
                 {"keys": [rsa_jwk("k1"), rsa_jwk("k2")]}]
    calls = []

    def fetcher(url):
        calls.append(url)
        return documents[min(len(calls) - 1, 1)]

    client = JWKSClient("https://idp.example/jwks.json", fetcher=fetcher,
                        ttl=100, min_refetch_interval=30, clock=clock)
    assert (await client.get_key("k1"))["kid"] == "k1"
    assert (await client.get_key("k1"))["kid"] == "k1"
    assert len(calls) == 1                      # cache hit
    # Rotation: unknown kid -> one refetch, new key found.
    assert (await client.get_key("k2"))["kid"] == "k2"
    assert len(calls) == 2
    # Forged kids are rate-limited: no more fetches inside interval.
    with pytest.raises(Unauthorized):
        await client.get_key("forged-1")
    with pytest.raises(Unauthorized):
        await client.get_key("forged-2")
    assert len(calls) == 2
    assert client.metrics["jwks_unknown_kid_rate_limited"] >= 1
    # After interval + TTL expiry, a normal refresh happens.
    clock.advance(200)
    assert (await client.get_key("k1"))["kid"] == "k1"
    assert len(calls) == 3


async def test_jwks_stale_on_error_then_503() -> None:
    clock = Clock()
    state = {"fail": False}

    def fetcher(url):
        if state["fail"]:
            raise ConnectionError("idp down")
        return {"keys": [rsa_jwk("k1")]}

    client = JWKSClient("https://idp.example/jwks.json", fetcher=fetcher,
                        ttl=100, max_stale=1000, clock=clock)
    await client.get_key("k1")
    state["fail"] = True
    clock.advance(200)                          # past TTL, within stale
    assert (await client.get_key("k1"))["kid"] == "k1"
    assert client.metrics["jwks_stale_served"] == 1
    clock.advance(2000)                         # past max_stale
    with pytest.raises(ServiceUnavailable):
        await client.get_key("k1")
    # No cache at all + fetch failure -> 503, not 401.
    cold = JWKSClient("https://idp.example/jwks.json", fetcher=fetcher,
                      clock=clock)
    with pytest.raises(ServiceUnavailable):
        await cold.get_key("k1")


async def test_jwks_single_flight_under_concurrency() -> None:
    clock = Clock()
    calls = 0

    async def fetcher(url):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return {"keys": [rsa_jwk("k1")]}

    client = JWKSClient("https://idp.example/jwks.json", fetcher=fetcher,
                        clock=clock)
    keys = await asyncio.gather(*(client.get_key("k1") for _ in range(25)))
    assert all(k["kid"] == "k1" for k in keys)
    assert calls == 1


async def test_jwks_bounded_keys() -> None:
    document = {"keys": [rsa_jwk(f"k{i}") for i in range(50)]}
    client = JWKSClient(fetcher=lambda: document, max_keys=8)
    await client.get_key("k0")
    assert len(client.cached_kids) == 8
    assert client.metrics["jwks_keys_truncated"] == 1


async def test_rs256_without_cryptography_is_clear_config_error() -> None:
    try:
        import cryptography  # noqa: F401
    except ImportError:
        pass
    else:
        pytest.skip("cryptography installed; round-trip test covers RS256")
    clock = Clock()
    verifier = JWTVerifier(issuer=ISSUER, audience=AUDIENCE, clock=clock,
                           jwks={"keys": [rsa_jwk("k1")]})
    with pytest.raises(AuthConfigError, match="cryptography"):
        await verifier.verify(rs_token(clock, "k1"))


async def test_rs256_es256_roundtrip_when_cryptography_present() -> None:
    crypto = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import (
        decode_dss_signature,
    )
    assert crypto
    clock = Clock()
    rsa_key = rsa.generate_private_key(65537, 2048)
    numbers = rsa_key.public_key().public_numbers()
    jwk_rsa = {"kty": "RSA", "kid": "rsa1", "use": "sig",
               "n": b64(numbers.n.to_bytes(256, "big")),
               "e": b64(numbers.e.to_bytes(3, "big"))}
    ec_key = ec.generate_private_key(ec.SECP256R1())
    ec_numbers = ec_key.public_key().public_numbers()
    jwk_ec = {"kty": "EC", "kid": "ec1", "use": "sig", "crv": "P-256",
              "x": b64(ec_numbers.x.to_bytes(32, "big")),
              "y": b64(ec_numbers.y.to_bytes(32, "big"))}
    verifier = JWTVerifier(issuer=ISSUER, audience=AUDIENCE, clock=clock,
                           jwks={"keys": [jwk_rsa, jwk_ec]})

    def token(alg, kid, sign):
        head = b64(json.dumps({"alg": alg, "typ": "JWT",
                               "kid": kid}).encode())
        body = b64(json.dumps(claims(clock)).encode())
        return f"{head}.{body}.{b64(sign(f'{head}.{body}'.encode()))}"

    rs = token("RS256", "rsa1", lambda data: rsa_key.sign(
        data, padding.PKCS1v15(), hashes.SHA256()))

    def es_sign(data):
        der = ec_key.sign(data, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    es = token("ES256", "ec1", es_sign)
    assert (await verifier.verify(rs)).sub == "user-1"
    assert (await verifier.verify(es)).sub == "user-1"
    with pytest.raises(Unauthorized):
        await verifier.verify(rs[:-4] + "AAAA")


# --------------------------------------------------------------- API keys

def test_api_key_store_hash_rotation_scopes_revoke() -> None:
    clock = Clock()
    store = ApiKeyStore(clock=clock)
    raw_old = store.generate("billing", scopes=("read",))
    raw_new = store.generate("billing", scopes=("read", "write"))
    # Raw keys are never stored; only sha256 hashes.
    assert raw_old not in str(store._records)
    assert hash_api_key(raw_old) in store._records
    assert store.verify(raw_old).scopes == frozenset({"read"})
    assert store.verify(raw_new).has_scopes("write")
    assert store.verify("dk_wrong") is None
    assert store.verify(None) is None
    # Rotation: revoke old only, new keeps working.
    assert store.revoke("billing", raw_key=raw_old) == 1
    assert store.verify(raw_old) is None
    assert store.verify(raw_new) is not None
    assert store.revoke("billing") == 1
    assert store.verify(raw_new) is None
    assert store.metrics["api_key_verified"] >= 3


def test_api_key_expiry_and_bounds() -> None:
    clock = Clock()
    store = ApiKeyStore(max_keys=2, clock=clock)
    expiring = store.generate("a", expires_at=clock.now + 10)
    store.generate("b")
    clock.advance(20)
    assert store.verify(expiring) is None
    store.generate("c")        # dead record evicted to make room
    with pytest.raises(AuthConfigError, match="full"):
        store.generate("d")
    with pytest.raises(AuthConfigError):
        store.add("x")
    # Pre-hashed records (loaded from a DB) verify the same way.
    raw = "dk_external"
    other = ApiKeyStore(clock=clock)
    other.add("svc", key_hash=hash_api_key(raw), scopes=("read",))
    assert other.verify(raw).sub == "svc"


# ---------------------------------------------------------- multi-header

async def test_multi_header_all_required_and_scope_intersection() -> None:
    store = ApiKeyStore()
    raw = store.generate("svc", scopes=("read", "write", "admin"))
    auth = MultiHeaderAuth([
        HeaderToken("X-API-Key", store),
        HeaderToken("X-Tenant-Token",
                    lambda cred: User(sub="tenant-9",
                                      scopes=frozenset({"read", "write"}))
                    if cred == "tenant-secret" else None),
    ])
    both = {"x-api-key": raw, "x-tenant-token": "tenant-secret"}
    user = await auth.authenticate(make_request(headers=both))
    assert user.scopes == frozenset({"read", "write"})  # intersection
    with pytest.raises(Unauthorized, match="X-Tenant-Token"):
        await auth.authenticate(make_request(headers={"x-api-key": raw}))
    with pytest.raises(Unauthorized, match="X-API-Key"):
        await auth.authenticate(make_request(
            headers={"x-api-key": "wrong",
                     "x-tenant-token": "tenant-secret"}))
    assert set(auth.security_schemes()) == {
        "header_x_api_key", "header_x_tenant_token"}
    with pytest.raises(AuthConfigError):
        MultiHeaderAuth([])


# --------------------------------------------------------------- sessions

def session_auth(clock=None, **kwargs) -> SessionAuth:
    kwargs.setdefault("secure", False)
    return SessionAuth(["a" * 40], clock=clock or Clock(), **kwargs)


def test_session_issue_flags_decode_tamper_expiry() -> None:
    clock = Clock()
    auth = SessionAuth(["a" * 40], clock=clock)  # secure=True default
    response = Response.json({})
    session = auth.issue(response, "user-7", scopes=("read",),
                         data={"theme": "dark"})
    cookies = response._set_cookies
    assert len(cookies) == 2
    session_cookie = next(c for c in cookies
                          if c.startswith("darter_session="))
    csrf_cookie = next(c for c in cookies if c.startswith("darter_csrf="))
    for flag in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"):
        assert flag in session_cookie
    assert "HttpOnly" not in csrf_cookie       # JS/forms must read it
    value = session_cookie.split(";")[0].split("=", 1)[1]
    import urllib.parse
    decoded = auth.decode(urllib.parse.unquote(value))
    assert decoded.sub == "user-7" and decoded.data == {"theme": "dark"}
    assert decoded.session_id == session.session_id
    assert auth.decode(value[:-2] + "AA") is None       # tampered
    clock.advance(auth.max_age + 1)
    assert auth.decode(urllib.parse.unquote(value)) is None  # expired
    with pytest.raises(AuthConfigError):
        SessionAuth(["short"])
    with pytest.raises(AuthConfigError, match="too large"):
        auth.encode("u", data={"blob": "x" * 4000})


def test_session_secret_rotation() -> None:
    clock = Clock()
    old = SessionAuth(["o" * 40], clock=clock, secure=False)
    value, _ = old.encode("user-1")
    rotated = SessionAuth(["n" * 40, "o" * 40], clock=clock, secure=False)
    assert rotated.decode(value).sub == "user-1"   # old still verifies
    new_value, _ = rotated.encode("user-1")
    assert old.decode(new_value) is None           # signed with new only


def test_csrf_double_submit_session_bound() -> None:
    clock = Clock()
    auth = session_auth(clock)
    value, session = auth.encode("user-1")
    token = auth.csrf_token(session)
    ok = make_request("POST", headers={"x-csrf-token": token},
                      cookies={"darter_session": value,
                               "darter_csrf": token})
    auth.verify_csrf(ok)
    missing = make_request("POST", cookies={"darter_session": value,
                                            "darter_csrf": token})
    with pytest.raises(Forbidden):
        auth.verify_csrf(missing)
    # Attacker-planted matching pair that is not session-bound fails.
    forged = make_request("POST", headers={"x-csrf-token": "planted"},
                          cookies={"darter_session": value,
                                   "darter_csrf": "planted"})
    with pytest.raises(Forbidden):
        auth.verify_csrf(forged)
    assert auth.metrics["csrf_ok"] == 1
    assert auth.metrics["csrf_rejected"] == 2


# ------------------------------------------------------------ integration

def test_app_oauth2_scheme_enforcement_and_openapi() -> None:
    clock = Clock()
    oauth = OAuth2Config(issuer=ISSUER, audience=AUDIENCE,
                         scopes={"read:items": "Read items"})
    # HS256 verifier behind the OAuth2-shaped scheme for a no-network
    # end-to-end run; production uses JWTVerifier(oauth) (JWKS/RS256).
    hs = hs_verifier(clock)
    app = darter.App()
    app.add_security_scheme("oauth2", oauth.security_scheme(hs))

    @app.get("/items", security=[{"oauth2": ["read:items"]}])
    async def items(request):
        return {"sub": request.state["auth"].sub}

    token = sign_hs256(claims(clock), SECRET)
    with TestClient(app) as client:
        assert client.get("/items").status_code == 401
        bad = client.get("/items", headers={"authorization": "Bearer x"})
        assert bad.status_code == 401
        assert bad.headers["content-type"] == "application/problem+json"
        ok = client.get("/items",
                        headers={"authorization": f"Bearer {token}"})
        assert ok.status_code == 200 and ok.json() == {"sub": "user-1"}
        schema = client.get("/openapi.json").json()
    flows = schema["components"]["securitySchemes"]["oauth2"]["flows"]
    assert flows["authorizationCode"]["authorizationUrl"] == \
        f"{ISSUER}/authorize"
    assert flows["clientCredentials"]["tokenUrl"] == \
        f"{ISSUER}/oauth/token"
    assert schema["paths"]["/items"]["get"]["security"] == \
        [{"oauth2": ["read:items"]}]


def test_app_dependency_scopes_and_middleware_exclusions() -> None:
    clock = Clock()
    verifier = hs_verifier(clock)
    app = darter.App()
    app.add_middleware(verifier.middleware(exclude_paths=("/healthz",)))

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/admin")
    async def admin(user=darter.Depends(require_scopes("admin"))):  # noqa: B008
        return {"sub": user.sub}

    token = sign_hs256(claims(clock), SECRET)
    admin_token = sign_hs256(claims(clock, scope="admin"), SECRET)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/admin").status_code == 401
        denied = client.get("/admin",
                            headers={"authorization": f"Bearer {token}"})
        assert denied.status_code == 403
        assert denied.json()["missing_scopes"] == ["admin"]
        ok = client.get("/admin",
                        headers={"authorization": f"Bearer {admin_token}"})
        assert ok.status_code == 200


def test_app_api_key_and_session_csrf_flow() -> None:
    clock = Clock()
    store = ApiKeyStore(clock=clock)
    raw = store.generate("svc", scopes=("read",))
    sessions = session_auth(clock)
    app = darter.App()
    app.add_security_scheme("api_key", store.security_scheme())

    @app.get("/data", security="api_key")
    async def data(request):
        return {"sub": request.state["auth"].sub}

    @app.post("/login")
    async def login(request):
        response = Response.json({"ok": True})
        sessions.issue(response, "user-7", scopes=("read",))
        return response

    transfer_dep = sessions.dependency("read", csrf=True)

    @app.post("/transfer")
    async def transfer(user=darter.Depends(transfer_dep)):  # noqa: B008
        return {"sub": user.sub}

    with TestClient(app) as client:
        assert client.get("/data").status_code == 401
        assert client.get("/data", headers={"x-api-key": raw}
                          ).json() == {"sub": "svc"}
        login_resp = client.post("/login")
        # TestClient collapses duplicate headers; drive the session
        # flow with cookies minted directly (same signing path).
        value, session = sessions.encode("user-7", scopes=("read",))
        csrf = sessions.csrf_token(session)
        cookie = f"darter_session={value}; darter_csrf={csrf}"
        assert login_resp.status_code == 200
        assert client.post("/transfer").status_code == 401
        no_csrf = client.post("/transfer", headers={"cookie": cookie})
        assert no_csrf.status_code == 403
        ok = client.post("/transfer", headers={
            "cookie": cookie, "x-csrf-token": csrf})
        assert ok.status_code == 200 and ok.json() == {"sub": "user-7"}


async def test_concurrent_hs256_verification() -> None:
    clock = Clock()
    verifier = hs_verifier(clock)
    token = sign_hs256(claims(clock), SECRET)
    users = await asyncio.gather(
        *(verifier.verify(token) for _ in range(50)))
    assert all(u.sub == "user-1" for u in users)
    assert verifier.metrics["jwt_verified"] == 50
    assert time.time() > 0  # sanity: real clock untouched by fakes
