"""Phase 5 integration: top-level exports, Swagger OAuth (PKCE +
redirect page), route scopes reaching verifiers, HTTPError passthrough
in security enforcement, request.state["route_path"], app.mount_admin.
"""

from __future__ import annotations

import time

import darter
from darter import (
    AuditLog,
    Flags,
    JobQueue,
    JWTVerifier,
    OAuth2Config,
    S3Storage,
    TenantMiddleware,
    TokenBucketRateLimiter,
    WebhookDispatcher,
    bearer,
    cache,
    mount_admin,
    page,
    sign_hs256,
)
from darter.auth import JWTVerifier as SubmoduleJWTVerifier
from darter.testing import TestClient

SECRET = "integration-secret-at-least-32-bytes!!"
ISSUER = "https://idp.example.com"


def _token(scopes: str = "read:items") -> str:
    now = int(time.time())
    return sign_hs256(
        {"iss": ISSUER, "aud": "https://api.example.com", "sub": "u1",
         "exp": now + 3600, "iat": now, "scope": scopes}, SECRET)


def _oauth_app(**app_kwargs) -> darter.App:
    oauth = OAuth2Config(
        issuer=ISSUER, audience="https://api.example.com",
        scopes={"read:items": "Read", "write:items": "Write"},
        client_id="swagger-client")
    verifier = JWTVerifier(issuer=ISSUER,
                           audience="https://api.example.com",
                           hs256_secret=SECRET)
    app = darter.App(**app_kwargs)
    app.add_security_scheme("oauth2", oauth.security_scheme(verifier))

    @app.get("/items", security=[{"oauth2": ["read:items"]}])
    async def items(request):
        return {"sub": request.state["auth"].sub,
                "route_path": request.state["route_path"]}

    @app.post("/items", security=[{"oauth2": ["write:items"]}])
    async def create(request):
        return {"ok": True}

    return app


def test_top_level_exports_are_the_submodule_objects():
    assert JWTVerifier is SubmoduleJWTVerifier
    for name in ("OAuth2Config", "TokenBucketRateLimiter", "JobQueue",
                 "WebhookDispatcher", "S3Storage", "TenantMiddleware",
                 "AuditLog", "Flags", "mount_admin", "cache", "page"):
        assert name in darter.__all__
        assert getattr(darter, name) is not None
    assert TokenBucketRateLimiter and JobQueue and WebhookDispatcher
    assert S3Storage and TenantMiddleware and AuditLog and Flags
    assert cache and mount_admin and page


def test_swagger_oauth_pkce_and_redirect_page():
    with TestClient(_oauth_app()) as client:
        docs = client.get("/docs")
        assert docs.status_code == 200
        body = docs.text
        assert '"initOAuth"' in body
        assert '"usePkceWithAuthorizationCodeGrant": true' in body
        assert '"clientId": "swagger-client"' in body
        assert ('"oauth2RedirectUrl": window.location.origin + '
                '"/docs/oauth2-redirect"') in body

        redirect = client.get("/docs/oauth2-redirect")
        assert redirect.status_code == 200
        assert "swaggerUIRedirectOauth2" in redirect.text
        assert "window.close()" in redirect.text

        schema = client.get("/openapi.json").json()
        assert "/docs/oauth2-redirect" not in schema["paths"]
        assert "/docs" not in schema["paths"]
        flows = schema["components"]["securitySchemes"]["oauth2"]["flows"]
        assert flows["authorizationCode"]["authorizationUrl"] == (
            ISSUER + "/authorize")


def test_swagger_oauth_under_prefix():
    with TestClient(_oauth_app(prefix="/custom")) as client:
        docs = client.get("/custom/docs")
        assert docs.status_code == 200
        assert '"/custom/docs/oauth2-redirect"' in docs.text
        assert client.get("/custom/docs/oauth2-redirect").status_code == 200
        assert client.get("/docs/oauth2-redirect").status_code == 404


def test_no_oauth_scheme_no_redirect_page():
    app = darter.App()

    @app.get("/x")
    async def x():
        return {}

    with TestClient(app) as client:
        assert "initOAuth" not in client.get("/docs").text
        assert client.get("/docs/oauth2-redirect").status_code == 404


def test_app_oauth_kwarg_enables_pkce_without_scheme_config():
    oauth = OAuth2Config(issuer=ISSUER, client_id="kwarg-client")
    app = darter.App(oauth=oauth)
    app.add_security_scheme(
        "oauth2", darter.oauth2(authorization_url=ISSUER + "/authorize",
                                token_url=ISSUER + "/oauth/token"))

    @app.get("/x", security="oauth2")
    async def x():
        return {}

    with TestClient(app) as client:
        body = client.get("/docs").text
        assert '"clientId": "kwarg-client"' in body
        assert client.get("/docs/oauth2-redirect").status_code == 200


def test_route_scopes_enforced_for_jwt():
    with TestClient(_oauth_app()) as client:
        read_only = {"authorization": f"Bearer {_token('read:items')}"}
        ok = client.get("/items", headers=read_only)
        assert ok.status_code == 200
        assert ok.json() == {"sub": "u1", "route_path": "/items"}

        denied = client.post("/items", headers=read_only)
        assert denied.status_code == 403  # not flattened to 401
        assert denied.json()["missing_scopes"] == ["write:items"]

        writer = {"authorization":
                  f"Bearer {_token('read:items write:items')}"}
        assert client.post("/items", headers=writer).status_code == 200
        assert client.get("/items").status_code == 401


def test_verify_http_errors_not_flattened_to_401():
    def forbidden(credential):
        raise darter.Forbidden("not allowed here")

    def unavailable(credential, request, scopes):
        raise darter.ServiceUnavailable("auth backend down")

    app = darter.App()
    app.add_security_scheme("a", bearer(verify=forbidden))
    app.add_security_scheme("b", bearer(verify=unavailable))

    @app.get("/a", security="a")
    async def a():
        return {}

    @app.get("/b", security=[{"b": ["read"]}])
    async def b():
        return {}

    with TestClient(app) as client:
        headers = {"authorization": "Bearer whatever"}
        assert client.get("/a", headers=headers).status_code == 403
        assert client.get("/b", headers=headers).status_code == 503


def test_verify_receives_route_scopes_keyword():
    seen = {}

    def verify(credential, scopes=()):
        seen["scopes"] = list(scopes)
        return {"sub": "u"}

    app = darter.App()
    app.add_security_scheme("b", bearer(verify=verify))

    @app.get("/x", security=[{"b": ["read", "write"]}])
    async def x(request):
        return {"auth": request.state["auth"]}

    with TestClient(app) as client:
        resp = client.get("/x", headers={"authorization": "Bearer t"})
        assert resp.status_code == 200
        assert seen["scopes"] == ["read", "write"]


def test_route_path_visible_to_outer_middleware():
    seen = {}

    async def auditish(request, next_call):
        seen["route_path"] = request.state.get("route_path")
        return await next_call()

    app = darter.App()
    app.add_middleware(auditish)

    @app.get("/users/{user_id}")
    async def user(user_id: int):
        return {"id": user_id}

    with TestClient(app) as client:
        assert client.get("/users/42").status_code == 200
        assert seen["route_path"] == "/users/{user_id}"


def test_app_mount_admin_deny_by_default_and_token():
    app = darter.App()

    @app.get("/x")
    async def x():
        return {}

    app.mount_admin(path="/admin", token="s3cret-token")
    app.mount_admin(path="/admin-open")  # no token: deny everything

    with TestClient(app) as client:
        assert client.get("/admin").status_code == 404
        assert client.get(
            "/admin", headers={"authorization": "Bearer wrong"}
        ).status_code == 404
        ok = client.get("/admin?format=json",
                        headers={"authorization": "Bearer s3cret-token"})
        assert ok.status_code == 200
        assert "routes" in ok.json()
        assert client.get(
            "/admin-open",
            headers={"authorization": "Bearer s3cret-token"}
        ).status_code == 404
