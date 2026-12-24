"""Production auth: OAuth2/JWT (JWKS), API keys, multi-header tokens,
signed session cookies + CSRF.

Beginner path — an identity provider (Auth0, Keycloak, Cognito, ...)
issues JWT access tokens; darter only *verifies* them:

    from darter.auth import JWTVerifier, OAuth2Config, require_scopes

    oauth = OAuth2Config(
        issuer="https://tenant.auth0.com/",
        audience="https://api.example.com",
        authorization_url="https://tenant.auth0.com/authorize",
        token_url="https://tenant.auth0.com/oauth/token",
        jwks_url="https://tenant.auth0.com/.well-known/jwks.json",
        scopes={"read:items": "Read items", "write:items": "Write items"},
    )
    verifier = JWTVerifier(oauth)          # RS256 via JWKS by default
    app.add_security_scheme("oauth2", oauth.security_scheme(verifier))

    @app.get("/items", security=[{"oauth2": ["read:items"]}])
    async def items(request):
        user = request.state["auth"]       # a darter.auth.User
        return {"sub": user.sub, "scopes": sorted(user.scopes)}

Design rules (the prod contract):

- **No new hard dependencies.** HS256, sessions, CSRF and API keys are
  stdlib-only. RS256/ES256 need the optional ``cryptography`` package;
  without it, verifying an RS/ES token raises :class:`AuthConfigError`
  naming the install (``pip install cryptography``) instead of
  silently accepting or rejecting everything.
- **Stateless, multi-worker correct.** JWT and session verification
  keep no per-user server state, so N SO_REUSEPORT workers / ECS
  Fargate tasks behind an ALB all answer identically with no sticky
  sessions and no shared store. The only cache is JWKS, per worker:
  each worker fetching the same small document on its own TTL is
  correct and cheap. API keys are the exception — the in-memory
  :class:`ApiKeyStore` is per worker; load the same hashed records
  into every worker at startup (they are read-mostly), or back it
  with your database via ``verify=``.
- **Bounded everything.** Token size, JWKS document size, cached key
  count, unknown-``kid`` refetch rate, session payload size and API
  key count all have caps; nothing grows with attacker input.
- **Cheap reject before crypto.** :func:`precheck_jwt` does the
  structural/expiry/issuer checks that need no signature. It is the
  exact contract a Rust kernel fast-reject implements before crossing
  into Python: size cap, 3 segments, base64url/JSON shape, ``alg``
  allowlist, ``exp``/``nbf`` window. Python re-runs it (defence in
  depth) so behaviour is identical on the pure-Python engine.
- **401 vs 403.** Missing/invalid/expired credential -> 401 problem
  details with ``WWW-Authenticate``. Authenticated but missing a
  scope -> 403 problem details (RFC 6750 ``insufficient_scope``).
  Auth infrastructure down (JWKS unreachable, no usable cache) ->
  503, never a misleading 401.
- **Metrics.** Every component exposes ``.metrics`` (a plain
  ``dict[str, int]`` of counters) and ``.metrics_snapshot()``; scrape
  or log them however you already do observability.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import secrets as _secrets
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import (
    Forbidden,
    HTTPError,
    ServiceUnavailable,
    Unauthorized,
    default_error_handler,
)
from .http import Request, Response
from .security import SecurityScheme, api_key, oauth2

__all__ = [
    "ApiKeyRecord",
    "ApiKeyStore",
    "AuthConfigError",
    "AuthMiddleware",
    "HeaderToken",
    "JWKSClient",
    "JWTVerifier",
    "MultiHeaderAuth",
    "OAuth2Config",
    "Session",
    "SessionAuth",
    "User",
    "generate_api_key",
    "hash_api_key",
    "pkce_pair",
    "precheck_jwt",
    "require_scopes",
    "sign_hs256",
]

_MAX_TOKEN_BYTES = 8192
_MAX_JWKS_BYTES = 256 * 1024
_CLOCK = Callable[[], float]


class AuthConfigError(RuntimeError):
    """Auth is misconfigured (missing optional dep, bad URLs/secrets).

    Deliberately NOT an HTTPError: this is an operator bug and must
    surface as a loud 500 / startup failure, never as a 401 that
    looks like the client's fault."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    if not value or any(ch not in
                         "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                         "abcdefghijklmnopqrstuvwxyz0123456789-_"
                         for ch in value):
        raise ValueError("invalid base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _is_loopback(host: str | None) -> bool:
    return host in ("localhost", "127.0.0.1", "::1")


def _require_https(url: str, what: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.netloc:
        return
    if parsed.scheme == "http" and _is_loopback(parsed.hostname):
        return  # local dev / tests only
    raise AuthConfigError(
        f"{what} must be an https URL (http allowed on loopback only): "
        f"{url!r}")


def _challenge(error: str | None = None, scope: Iterable[str] = ()) -> dict[str, str]:
    parts = ['Bearer realm="darter"']
    if error:
        parts.append(f'error="{error}"')
    joined = " ".join(scope)
    if joined:
        parts.append(f'scope="{joined}"')
    return {"www-authenticate": ", ".join(parts)}


def _unauthorized(detail: str, *, error: str = "invalid_token") -> Unauthorized:
    return Unauthorized(detail, headers=_challenge(error),
                        extensions={"auth_error": error})


class _Metrics:
    """Counter dict shared by all auth components."""

    def __init__(self) -> None:
        self.metrics: dict[str, int] = {}

    def _count(self, name: str, by: int = 1) -> None:
        self.metrics[name] = self.metrics.get(name, 0) + by

    def metrics_snapshot(self) -> dict[str, int]:
        return dict(self.metrics)


# --------------------------------------------------------------------------
# User / scopes
# --------------------------------------------------------------------------

def _claim_scopes(claims: Mapping[str, Any]) -> frozenset[str]:
    found: set[str] = set()
    for key in ("scope", "scp", "permissions"):
        value = claims.get(key)
        if isinstance(value, str):
            found.update(value.split())
        elif isinstance(value, (list, tuple)):
            found.update(str(item) for item in value if item)
    return frozenset(found)


@dataclass(frozen=True)
class User:
    """The authenticated principal. ``claims`` is the raw JWT payload
    (or the record dict for API keys / sessions); everything else is
    lifted out for convenience. Truthy always, so security.py's
    falsy-identity check never rejects a real user."""

    sub: str
    scopes: frozenset[str] = frozenset()
    claims: Mapping[str, Any] = field(default_factory=dict)
    name: str | None = None
    email: str | None = None
    client_id: str | None = None
    roles: frozenset[str] = frozenset()
    auth_method: str = "jwt"  # jwt | api_key | session | header

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any],
                    *, auth_method: str = "jwt") -> User:
        roles = claims.get("roles") or claims.get("role") or ()
        if isinstance(roles, str):
            roles = roles.split()
        return cls(
            sub=str(claims.get("sub") or claims.get("client_id")
                    or claims.get("azp") or ""),
            scopes=_claim_scopes(claims),
            claims=dict(claims),
            name=claims.get("name"),
            email=claims.get("email"),
            client_id=claims.get("client_id") or claims.get("azp"),
            roles=frozenset(str(r) for r in roles),
            auth_method=auth_method,
        )

    def has_scopes(self, *required: str) -> bool:
        return set(required) <= self.scopes

    def missing_scopes(self, required: Iterable[str]) -> list[str]:
        return sorted(set(required) - self.scopes)

    def as_dict(self) -> dict[str, Any]:
        return {"sub": self.sub, "scopes": sorted(self.scopes),
                "name": self.name, "email": self.email,
                "client_id": self.client_id,
                "roles": sorted(self.roles),
                "auth_method": self.auth_method}


def _coerce_user(identity: Any, *, auth_method: str) -> User | None:
    if identity is None or identity is False:
        return None
    if isinstance(identity, User):
        return identity
    if isinstance(identity, Mapping):
        return User.from_claims(identity, auth_method=auth_method)
    return User(sub=str(identity), auth_method=auth_method)


def _check_scopes(user: User, required: Iterable[str]) -> None:
    missing = user.missing_scopes(required)
    if missing:
        raise Forbidden(
            "insufficient scope: missing " + ", ".join(missing),
            headers=_challenge("insufficient_scope", missing),
            extensions={"auth_error": "insufficient_scope",
                        "missing_scopes": missing,
                        "required_scopes": sorted(set(required))})


def require_scopes(*required: str, state_key: str = "auth") -> Callable[..., Any]:
    """Dependency/guard: the request must already carry a ``User``
    (from a security scheme, middleware, or an earlier dependency)
    holding every named scope.

        @app.get("/admin", security=[{"oauth2": ["admin"]}])
        async def admin(user=Depends(require_scopes("admin"))): ...

    No identity at all -> 401; identity without the scopes -> 403
    problem details with ``missing_scopes``. Returns the User."""
    wanted = tuple(required)

    async def guard(request: Request) -> User:
        identity = request.state.get(state_key)
        user = _coerce_user(identity, auth_method="jwt")
        if user is None or not user.sub:
            raise _unauthorized("authentication required")
        _check_scopes(user, wanted)
        return user

    guard.required_scopes = wanted  # type: ignore[attr-defined]
    return guard


# --------------------------------------------------------------------------
# JWT: cheap pre-check (Rust fast-reject contract) + signing for HS256
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PrecheckedToken:
    header: dict[str, Any]
    claims: dict[str, Any]
    signing_input: bytes
    signature: bytes

    @property
    def alg(self) -> str:
        return str(self.header.get("alg") or "")

    @property
    def kid(self) -> str | None:
        kid = self.header.get("kid")
        return str(kid) if kid else None


def precheck_jwt(token: str, *, algorithms: Iterable[str],
                 now: float | None = None, leeway: float = 60.0,
                 max_bytes: int = _MAX_TOKEN_BYTES) -> PrecheckedToken:
    """Structural + time-window validation, NO signature check.

    This is the fast-reject contract: everything here is O(token)
    string/JSON work a Rust kernel can do before waking Python, so
    garbage/expired tokens never pay for crypto or a handler. It
    never *accepts* a token — :class:`JWTVerifier` always verifies
    the signature afterwards. Raises 401 problem details."""
    if not isinstance(token, str) or not token or len(token) > max_bytes:
        raise _unauthorized("malformed token")
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise _unauthorized("malformed token")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError) as exc:
        raise _unauthorized("malformed token") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise _unauthorized("malformed token")
    alg = header.get("alg")
    if alg not in set(algorithms):
        # Covers alg=none and alg-confusion (e.g. HS256 presented to
        # an RS256-only verifier) before any key is touched.
        raise _unauthorized(f"unsupported alg: {alg!r}")
    if header.get("typ") not in (None, "JWT", "at+jwt"):
        raise _unauthorized("unsupported token type")
    moment = time.time() if now is None else now
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise _unauthorized("token has no exp")
    if moment > float(exp) + leeway:
        raise _unauthorized("token expired", error="invalid_token")
    nbf = claims.get("nbf")
    if nbf is not None:
        if not isinstance(nbf, (int, float)) or isinstance(nbf, bool):
            raise _unauthorized("malformed nbf")
        if moment + leeway < float(nbf):
            raise _unauthorized("token not yet valid")
    iat = claims.get("iat")
    if iat is not None and isinstance(iat, (int, float)) \
            and float(iat) > moment + leeway:
        raise _unauthorized("token issued in the future")
    return PrecheckedToken(header=header, claims=claims,
                           signing_input=f"{parts[0]}.{parts[1]}".encode(),
                           signature=signature)


def sign_hs256(claims: Mapping[str, Any], secret: str | bytes, *,
               kid: str | None = None,
               headers: Mapping[str, Any] | None = None) -> str:
    """Mint an HS256 JWT (stdlib). For tests, internal service tokens
    and local dev — user-facing tokens should come from your IdP."""
    header: dict[str, Any] = {"alg": "HS256", "typ": "JWT"}
    if kid:
        header["kid"] = kid
    header.update(headers or {})
    key = secret.encode() if isinstance(secret, str) else secret
    signing_input = ".".join((
        _b64url_encode(json.dumps(header, separators=(",", ":")).encode()),
        _b64url_encode(json.dumps(dict(claims),
                                  separators=(",", ":")).encode())))
    signature = hmac.new(key, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(signature)}"


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge) for authorization-code+PKCE."""
    verifier = _b64url_encode(_secrets.token_bytes(32))
    challenge = _b64url_encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


# --------------------------------------------------------------------------
# OAuth2 configuration + OpenAPI flows
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class OAuth2Config:
    """Everything darter needs to document OAuth2 in OpenAPI/Swagger
    and verify the resulting bearer JWTs.

    URLs left as None are derived from ``issuer`` with the common
    Auth0-style layout (``/authorize``, ``/oauth/token``,
    ``/.well-known/jwks.json``) — providers differ (Keycloak:
    ``/protocol/openid-connect/...``), so pass them explicitly in
    production. ``flows`` selects which OpenAPI flows are emitted:
    ``authorization_code`` (humans, PKCE) and/or
    ``client_credentials`` (machine-to-machine)."""

    issuer: str
    audience: str | tuple[str, ...] | None = None
    authorization_url: str | None = None
    token_url: str | None = None
    jwks_url: str | None = None
    refresh_url: str | None = None
    scopes: Mapping[str, str] = field(default_factory=dict)
    flows: tuple[str, ...] = ("authorization_code", "client_credentials")
    client_id: str | None = None  # Swagger Authorize prefill only

    def __post_init__(self) -> None:
        _require_https(self.issuer, "issuer")
        base = self.issuer.rstrip("/")
        object.__setattr__(self, "issuer", base)
        defaults = {"authorization_url": f"{base}/authorize",
                    "token_url": f"{base}/oauth/token",
                    "jwks_url": f"{base}/.well-known/jwks.json"}
        for name, derived in defaults.items():
            value = getattr(self, name)
            if value is None:
                object.__setattr__(self, name, derived)
            else:
                _require_https(value, name)
        if self.refresh_url:
            _require_https(self.refresh_url, "refresh_url")
        unknown = set(self.flows) - {"authorization_code",
                                     "client_credentials"}
        if unknown or not self.flows:
            raise AuthConfigError(
                f"flows must be authorization_code/client_credentials: "
                f"{self.flows!r}")
        if isinstance(self.audience, str):
            object.__setattr__(self, "audience", (self.audience,))

    def flows_dict(self) -> dict[str, Any]:
        """OpenAPI 3.1 ``flows`` object. Swagger UI runs the
        authorization-code redirect from ``authorizationUrl`` and
        exchanges the code at ``tokenUrl``; PKCE is switched on via
        :meth:`swagger_init_oauth` (the flows object itself has no
        PKCE flag in OpenAPI)."""
        scopes = dict(self.scopes)
        flows: dict[str, Any] = {}
        if "authorization_code" in self.flows:
            flow: dict[str, Any] = {
                "authorizationUrl": self.authorization_url,
                "tokenUrl": self.token_url,
                "scopes": scopes,
            }
            if self.refresh_url:
                flow["refreshUrl"] = self.refresh_url
            flows["authorizationCode"] = flow
        if "client_credentials" in self.flows:
            flows["clientCredentials"] = {
                "tokenUrl": self.token_url, "scopes": scopes}
        return flows

    def swagger_init_oauth(self, client_id: str | None = None) -> dict[str, Any]:
        """Swagger UI ``initOAuth`` config enabling PKCE (S256) for the
        Authorize redirect. Coordinator hook: openapi.py must pass
        this to SwaggerUIBundle as ``initOAuth`` — without it Swagger
        still redirects, but without ``code_challenge``."""
        return {"clientId": client_id or self.client_id or "",
                "usePkceWithAuthorizationCodeGrant": True,
                "scopes": " ".join(self.scopes)}

    def authorization_url_for(self, *, redirect_uri: str, state: str,
                              scopes: Iterable[str] = (),
                              code_challenge: str | None = None,
                              nonce: str | None = None,
                              audience: str | None = None) -> str:
        """Build the IdP redirect URL (what Swagger constructs, for
        your own login button). Pair with :func:`pkce_pair`."""
        _require_https(redirect_uri, "redirect_uri")
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": self.client_id or "",
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(scopes) or " ".join(self.scopes),
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        if nonce:
            params["nonce"] = nonce
        aud = audience or (self.audience[0] if self.audience else None)
        if aud:
            params["audience"] = aud
        return (f"{self.authorization_url}?"
                f"{urllib.parse.urlencode(params)}")

    def security_scheme(self, verifier: JWTVerifier | None = None,
                        *, description: str | None = None) -> SecurityScheme:
        """security.py-compatible scheme: register with
        ``app.add_security_scheme("oauth2", oauth.security_scheme(v))``
        and require per route with ``security=[{"oauth2": [scopes]}]``.
        With a verifier, enforcement is on; without, docs-only."""
        return oauth2(flows=self.flows_dict(),
                      verify=verifier.verify if verifier else None,
                      description=description, oauth_config=self)


# --------------------------------------------------------------------------
# JWKS fetch/cache
# --------------------------------------------------------------------------

def _default_jwks_fetcher(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url, headers={"accept": "application/json",
                      "user-agent": "darter-auth"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https enforced by caller
        raw = response.read(_MAX_JWKS_BYTES + 1)
    if len(raw) > _MAX_JWKS_BYTES:
        raise ValueError("JWKS document too large")
    return json.loads(raw)


class JWKSClient(_Metrics):
    """JWKS cache: TTL refresh, key rotation, stale-on-error.

    - Fresh cache (age < ``ttl``) answers without network.
    - Unknown ``kid`` (rotation) triggers ONE refetch; further
      unknown-kid refetches are rate-limited to one per
      ``min_refetch_interval`` so forged kids cannot turn your API
      into a JWKS-fetch amplifier.
    - Fetch failure with a cached key serves stale until
      ``max_stale`` seconds old; past that (or with no cache) the
      caller gets 503, not 401.
    - Concurrent refreshes single-flight behind one lock.
    - ``fetcher`` is injectable (sync or async, returns the parsed
      JWKS dict); tests never touch the network. ``clock`` likewise.

    Per-worker cache: with N workers each fetches independently on
    its own TTL — correct, no shared state needed (Fargate-safe)."""

    def __init__(self, url: str | None = None, *,
                 fetcher: Callable[..., Any] | None = None,
                 ttl: float = 3600.0, max_stale: float = 86400.0,
                 min_refetch_interval: float = 30.0,
                 timeout: float = 5.0, max_keys: int = 32,
                 clock: _CLOCK = time.time) -> None:
        super().__init__()
        if url is None and fetcher is None:
            raise AuthConfigError("JWKSClient needs a url or a fetcher")
        if url is not None:
            _require_https(url, "jwks_url")
        if ttl <= 0 or max_stale < ttl or max_keys < 1:
            raise AuthConfigError("invalid JWKS ttl/max_stale/max_keys")
        self.url = url
        self._fetcher = fetcher
        self.ttl = ttl
        self.max_stale = max_stale
        self.min_refetch_interval = min_refetch_interval
        self.timeout = timeout
        self.max_keys = max_keys
        self._clock = clock
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at: float | None = None
        self._last_unknown_refetch: float | None = None
        self._lock = asyncio.Lock()

    @property
    def cached_kids(self) -> list[str]:
        return sorted(self._keys)

    def _fresh(self) -> bool:
        return (self._fetched_at is not None
                and self._clock() - self._fetched_at < self.ttl)

    async def _fetch(self) -> None:
        """Fetch + replace cache. Caller holds the lock. Raises on
        failure, leaving the old cache untouched (stale-on-error)."""
        if self._fetcher is not None:
            result = self._fetcher(self.url) \
                if _takes_arg(self._fetcher) else self._fetcher()
            if inspect.isawaitable(result):
                result = await result
            document = result
        else:
            assert self.url is not None  # noqa: S101 - constructor invariant
            document = await asyncio.to_thread(
                _default_jwks_fetcher, self.url, self.timeout)
        if isinstance(document, (bytes, str)):
            if len(document) > _MAX_JWKS_BYTES:
                raise ValueError("JWKS document too large")
            document = json.loads(document)
        keys = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(keys, list):
            raise ValueError("JWKS document has no keys list")
        parsed: dict[str, dict[str, Any]] = {}
        for jwk in keys[: self.max_keys]:
            if isinstance(jwk, dict) and jwk.get("kid") \
                    and jwk.get("kty") in ("RSA", "EC"):
                if jwk.get("use") in (None, "sig"):
                    parsed[str(jwk["kid"])] = jwk
        if not parsed:
            raise ValueError("JWKS document has no usable signing keys")
        if len(keys) > self.max_keys:
            self._count("jwks_keys_truncated")
        self._keys = parsed
        self._fetched_at = self._clock()
        self._count("jwks_fetch")

    async def get_key(self, kid: str | None) -> dict[str, Any]:
        """JWK for ``kid`` (or the sole cached key when kid is None)."""
        if kid is not None and kid in self._keys and self._fresh():
            self._count("jwks_cache_hit")
            return self._keys[kid]
        if kid is None and len(self._keys) == 1 and self._fresh():
            self._count("jwks_cache_hit")
            return next(iter(self._keys.values()))
        async with self._lock:
            # Re-check inside the lock: a concurrent task may have
            # just refreshed (single-flight).
            if kid is not None and kid in self._keys and self._fresh():
                self._count("jwks_cache_hit")
                return self._keys[kid]
            unknown_kid = kid is not None and kid not in self._keys \
                and self._fetched_at is not None
            if unknown_kid and self._fresh():
                now = self._clock()
                if self._last_unknown_refetch is not None and \
                        now - self._last_unknown_refetch \
                        < self.min_refetch_interval:
                    self._count("jwks_unknown_kid_rate_limited")
                    raise _unauthorized("unknown signing key")
                self._last_unknown_refetch = now
                self._count("jwks_unknown_kid_refetch")
            try:
                await self._fetch()
            except Exception as exc:  # noqa: BLE001 - fetch boundary
                self._count("jwks_fetch_error")
                stale = self._stale_key(kid)
                if stale is not None:
                    self._count("jwks_stale_served")
                    return stale
                raise ServiceUnavailable(
                    "signing keys unavailable",
                    extensions={"auth_error": "jwks_unavailable"}) from exc
            if kid is None:
                if len(self._keys) == 1:
                    return next(iter(self._keys.values()))
                raise _unauthorized("token has no kid")
            key = self._keys.get(kid)
            if key is None:
                self._count("jwks_unknown_kid")
                raise _unauthorized("unknown signing key")
            return key

    def _stale_key(self, kid: str | None) -> dict[str, Any] | None:
        if self._fetched_at is None:
            return None
        if self._clock() - self._fetched_at > self.max_stale:
            return None
        if kid is not None:
            return self._keys.get(kid)
        if len(self._keys) == 1:
            return next(iter(self._keys.values()))
        return None


def _takes_arg(fn: Callable[..., Any]) -> bool:
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return False
    return len(params) >= 1


# --------------------------------------------------------------------------
# JWT verification
# --------------------------------------------------------------------------

def _verify_rs256(jwk: Mapping[str, Any], signing_input: bytes,
                  signature: bytes) -> None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.rsa import (
            RSAPublicNumbers,
        )
    except ImportError as exc:
        raise AuthConfigError(
            "RS256 verification needs the optional 'cryptography' "
            "package: pip install cryptography") from exc
    if jwk.get("kty") != "RSA":
        raise _unauthorized("signing key is not RSA")
    try:
        numbers = RSAPublicNumbers(
            e=int.from_bytes(_b64url_decode(str(jwk["e"])), "big"),
            n=int.from_bytes(_b64url_decode(str(jwk["n"])), "big"))
        numbers.public_key().verify(
            signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise _unauthorized("invalid signature") from exc
    except (KeyError, ValueError) as exc:
        raise _unauthorized("malformed signing key") from exc


def _verify_es256(jwk: Mapping[str, Any], signing_input: bytes,
                  signature: bytes) -> None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import (
            encode_dss_signature,
        )
    except ImportError as exc:
        raise AuthConfigError(
            "ES256 verification needs the optional 'cryptography' "
            "package: pip install cryptography") from exc
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise _unauthorized("signing key is not EC P-256")
    if len(signature) != 64:
        raise _unauthorized("invalid signature")
    try:
        numbers = ec.EllipticCurvePublicNumbers(
            x=int.from_bytes(_b64url_decode(str(jwk["x"])), "big"),
            y=int.from_bytes(_b64url_decode(str(jwk["y"])), "big"),
            curve=ec.SECP256R1())
        der = encode_dss_signature(
            int.from_bytes(signature[:32], "big"),
            int.from_bytes(signature[32:], "big"))
        numbers.public_key().verify(
            der, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise _unauthorized("invalid signature") from exc
    except (KeyError, ValueError) as exc:
        raise _unauthorized("malformed signing key") from exc


class JWTVerifier(_Metrics):
    """Verify bearer JWTs -> :class:`User`.

    Exactly one key source: an :class:`OAuth2Config` (JWKS from the
    IdP, RS256/ES256), an explicit ``jwks=`` client / static JWKS
    dict, or ``hs256_secret=`` (str/bytes, or ``{kid: secret}`` for
    rotation). ``algorithms`` is an allowlist checked before any key
    lookup; the default follows the key source and never mixes HS
    with RS (alg-confusion safe)."""

    def __init__(self, config: OAuth2Config | None = None, *,
                 issuer: str | None = None,
                 audience: str | Iterable[str] | None = None,
                 jwks: JWKSClient | Mapping[str, Any] | None = None,
                 jwks_fetcher: Callable[..., Any] | None = None,
                 hs256_secret: str | bytes | Mapping[str, str | bytes]
                 | None = None,
                 algorithms: Iterable[str] | None = None,
                 leeway: float = 60.0,
                 required_scopes: Iterable[str] = (),
                 require_sub: bool = True,
                 clock: _CLOCK = time.time) -> None:
        super().__init__()
        self.config = config
        self.issuer = (issuer or (config.issuer if config else None)
                       or "").rstrip("/") or None
        aud = audience if audience is not None else (
            config.audience if config else None)
        self.audience: tuple[str, ...] = \
            (aud,) if isinstance(aud, str) else tuple(aud or ())
        self.leeway = leeway
        self.required_scopes = tuple(required_scopes)
        self.require_sub = require_sub
        self._clock = clock
        self._secrets: dict[str | None, bytes] = {}
        self.jwks: JWKSClient | None = None
        if hs256_secret is not None and (jwks is not None or config):
            raise AuthConfigError(
                "pass hs256_secret OR a JWKS source, not both")
        if hs256_secret is not None:
            items = hs256_secret.items() \
                if isinstance(hs256_secret, Mapping) \
                else [(None, hs256_secret)]
            for kid, secret in items:
                raw = secret.encode() if isinstance(secret, str) else secret
                if len(raw) < 32:
                    raise AuthConfigError(
                        "HS256 secret must be at least 32 bytes")
                self._secrets[kid] = raw
            default_algs: tuple[str, ...] = ("HS256",)
        else:
            if isinstance(jwks, JWKSClient):
                self.jwks = jwks
            elif isinstance(jwks, Mapping):
                document = dict(jwks)
                self.jwks = JWKSClient(fetcher=lambda: document,
                                       clock=clock)
            elif config is not None or jwks_fetcher is not None:
                self.jwks = JWKSClient(
                    config.jwks_url if config else None,
                    fetcher=jwks_fetcher, clock=clock)
            else:
                raise AuthConfigError(
                    "JWTVerifier needs an OAuth2Config, jwks=, "
                    "jwks_fetcher=, or hs256_secret=")
            default_algs = ("RS256", "ES256")
        self.algorithms: tuple[str, ...] = \
            tuple(algorithms) if algorithms else default_algs
        bad = set(self.algorithms) - {"HS256", "RS256", "ES256"}
        if bad or not self.algorithms:
            raise AuthConfigError(f"unsupported algorithms: {bad or 'none'}")
        if self._secrets and set(self.algorithms) != {"HS256"}:
            raise AuthConfigError("hs256_secret only supports HS256")
        if self.jwks is not None and "HS256" in self.algorithms:
            raise AuthConfigError(
                "HS256 with JWKS keys is alg confusion; refusing")

    async def verify(self, token: str,
                     scopes: Iterable[str] = ()) -> User:
        """security.py ``verify`` callable shape: token -> User,
        raising 401/403/503 problem details on failure. ``scopes``
        are the route's required scopes (from
        ``security=[{"oauth2": [...]}]``), checked on top of the
        verifier's own ``required_scopes``; missing -> 403."""
        try:
            user = await self._verify(token, scopes)
        except Unauthorized:
            self._count("jwt_rejected")
            raise
        except Forbidden:
            self._count("jwt_insufficient_scope")
            raise
        self._count("jwt_verified")
        return user

    async def _verify(self, token: str,
                      scopes: Iterable[str] = ()) -> User:
        checked = precheck_jwt(token, algorithms=self.algorithms,
                               now=self._clock(), leeway=self.leeway)
        claims = checked.claims
        if self.issuer is not None:
            iss = str(claims.get("iss") or "").rstrip("/")
            if not hmac.compare_digest(iss, self.issuer):
                raise _unauthorized("wrong issuer")
        if self.audience:
            aud_claim = claims.get("aud")
            presented = {aud_claim} if isinstance(aud_claim, str) else \
                set(aud_claim) if isinstance(aud_claim, list) else set()
            if not presented & set(self.audience):
                raise _unauthorized("wrong audience")
        if checked.alg == "HS256":
            secret = self._secrets.get(checked.kid) \
                or self._secrets.get(None)
            if secret is None:
                raise _unauthorized("unknown signing key")
            expected = hmac.new(secret, checked.signing_input,
                                hashlib.sha256).digest()
            if not hmac.compare_digest(expected, checked.signature):
                raise _unauthorized("invalid signature")
        else:
            assert self.jwks is not None  # noqa: S101 - constructor invariant
            jwk = await self.jwks.get_key(checked.kid)
            if checked.alg == "RS256":
                _verify_rs256(jwk, checked.signing_input, checked.signature)
            else:
                _verify_es256(jwk, checked.signing_input, checked.signature)
        user = User.from_claims(claims)
        if self.require_sub and not user.sub:
            raise _unauthorized("token has no sub")
        _check_scopes(user, (*self.required_scopes, *scopes))
        return user

    def dependency(self, *required_scopes: str) -> Callable[..., Any]:
        """``Depends(verifier.dependency("read"))`` -> User (401/403)."""
        wanted = tuple(required_scopes)

        async def dep(request: Request) -> User:
            token = _bearer_token(request)
            if token is None:
                raise _unauthorized("missing bearer token")
            user = await self.verify(token)
            _check_scopes(user, wanted)
            request.state["auth"] = user
            request.state["user"] = user
            return user

        return dep

    def middleware(self, *, exclude_paths: Iterable[str] = (),
                   required_scopes: Iterable[str] = ()) -> AuthMiddleware:
        return AuthMiddleware(self.dependency(*required_scopes),
                              exclude_paths=exclude_paths)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


class AuthMiddleware(_Metrics):
    """``async mw(request, next_call)`` wrapper around any
    ``request -> User`` authenticator (JWT dependency, session
    require, multi-header auth). ``exclude_paths`` are exact paths or
    ``/prefix/*`` patterns (health checks, login, docs)."""

    def __init__(self, authenticate: Callable[..., Any], *,
                 exclude_paths: Iterable[str] = ()) -> None:
        super().__init__()
        self._authenticate = authenticate
        self._exclude = tuple(exclude_paths)

    def _excluded(self, path: str) -> bool:
        return any(path == pattern or
                   (pattern.endswith("/*")
                    and path.startswith(pattern[:-1]))
                   for pattern in self._exclude)

    async def __call__(self, request: Request, next_call: Any) -> Response:
        if self._excluded(request.path):
            self._count("auth_excluded")
            return await next_call()
        try:
            user = self._authenticate(request)
            if inspect.isawaitable(user):
                user = await user
        except HTTPError as exc:
            # Render here, not by raising: outer middleware
            # (app.add_middleware) wraps error mapping, so a raised
            # HTTPError there would escape as a 500. Returning the
            # problem response is correct in both chains. Config
            # errors (AuthConfigError) still propagate loudly.
            self._count("auth_rejected")
            return default_error_handler(exc, instance=request.path)
        if user is not None:
            request.state.setdefault("auth", user)
            request.state.setdefault("user", user)
        self._count("auth_ok")
        return await next_call()


# --------------------------------------------------------------------------
# API keys (hashed at rest, rotation, per-key scopes)
# --------------------------------------------------------------------------

def hash_api_key(raw_key: str) -> str:
    """SHA-256 hex of a raw key — store THIS, never the raw key.
    Fast hashing is correct here only because generated keys carry
    256 bits of entropy; do not use human-chosen passwords as keys."""
    return hashlib.sha256(raw_key.encode()).hexdigest()


def generate_api_key(prefix: str = "dk") -> str:
    return f"{prefix}_{_b64url_encode(_secrets.token_bytes(32))}"


@dataclass
class ApiKeyRecord:
    key_id: str                 # owner / label, e.g. "billing-svc"
    key_hash: str               # hash_api_key(raw)
    scopes: frozenset[str] = frozenset()
    expires_at: float | None = None
    disabled: bool = False
    created_at: float = field(default_factory=time.time)
    last_used_at: float | None = None


class ApiKeyStore(_Metrics):
    """Hashed API keys with rotation: several active records may share
    a ``key_id`` (old + new during rotation), each with its own
    scopes/expiry. Bounded at ``max_keys`` records (expired/disabled
    evicted first). Thread-safe for sync callers; per-worker in
    memory — seed every worker with the same records at startup."""

    def __init__(self, *, max_keys: int = 10_000,
                 clock: _CLOCK = time.time) -> None:
        super().__init__()
        self.max_keys = max_keys
        self._clock = clock
        self._records: dict[str, ApiKeyRecord] = {}  # key_hash -> record
        self._lock = threading.RLock()

    def __len__(self) -> int:
        return len(self._records)

    def add(self, key_id: str, *, raw_key: str | None = None,
            key_hash: str | None = None,
            scopes: Iterable[str] = (),
            expires_at: float | None = None) -> ApiKeyRecord:
        if (raw_key is None) == (key_hash is None):
            raise AuthConfigError("pass exactly one of raw_key/key_hash")
        digest = hash_api_key(raw_key) if raw_key else str(key_hash)
        if len(digest) != 64:
            raise AuthConfigError("key_hash must be sha256 hex")
        record = ApiKeyRecord(key_id=key_id, key_hash=digest,
                              scopes=frozenset(scopes),
                              expires_at=expires_at,
                              created_at=self._clock())
        with self._lock:
            if digest not in self._records \
                    and len(self._records) >= self.max_keys:
                self._evict_dead()
            if digest not in self._records \
                    and len(self._records) >= self.max_keys:
                raise AuthConfigError(
                    f"API key store full ({self.max_keys}); "
                    "revoke or raise max_keys")
            self._records[digest] = record
        return record

    def generate(self, key_id: str, *, scopes: Iterable[str] = (),
                 expires_at: float | None = None,
                 prefix: str = "dk") -> str:
        """Create a key; returns the raw value ONCE (only its hash is
        kept). Rotation = generate a second key for the same key_id,
        deploy it, then revoke the old one."""
        raw = generate_api_key(prefix)
        self.add(key_id, raw_key=raw, scopes=scopes,
                 expires_at=expires_at)
        self._count("api_key_generated")
        return raw

    def _evict_dead(self) -> None:
        now = self._clock()
        dead = [digest for digest, record in self._records.items()
                if record.disabled
                or (record.expires_at is not None
                    and record.expires_at <= now)]
        for digest in dead:
            del self._records[digest]
        if dead:
            self._count("api_key_evicted", len(dead))

    def revoke(self, key_id: str, *, raw_key: str | None = None) -> int:
        """Disable one key (raw_key given) or every key for key_id.
        Returns how many were revoked."""
        count = 0
        with self._lock:
            for record in self._records.values():
                if record.key_id != key_id or record.disabled:
                    continue
                if raw_key is not None and not hmac.compare_digest(
                        record.key_hash, hash_api_key(raw_key)):
                    continue
                record.disabled = True
                count += 1
        self._count("api_key_revoked", count)
        return count

    def verify(self, raw_key: str | None,
               scopes: Iterable[str] = ()) -> User | None:
        """security.py verify shape: raw key -> User or None.
        Lookup is by SHA-256 of the presented key, then a
        constant-time compare of the stored digest. With ``scopes``
        (the route's required scopes) a valid key missing one raises
        403 instead of returning the user."""
        if not raw_key or len(raw_key) > 512:
            self._count("api_key_rejected")
            return None
        digest = hash_api_key(raw_key)
        with self._lock:
            record = self._records.get(digest)
            if record is None or not hmac.compare_digest(
                    record.key_hash, digest):
                self._count("api_key_rejected")
                return None
            if record.disabled or (record.expires_at is not None
                                   and record.expires_at <= self._clock()):
                self._count("api_key_rejected")
                return None
            record.last_used_at = self._clock()
            user = User(sub=record.key_id, scopes=record.scopes,
                        claims={"sub": record.key_id,
                                "key_id": record.key_id},
                        auth_method="api_key")
        self._count("api_key_verified")
        _check_scopes(user, tuple(scopes))
        return user

    def dependency(self, *required_scopes: str,
                   header: str = "X-API-Key") -> Callable[..., Any]:
        wanted = tuple(required_scopes)

        async def dep(request: Request) -> User:
            user = self.verify(request.headers.get(header))
            if user is None:
                raise _unauthorized("missing or invalid API key",
                                    error="invalid_token")
            _check_scopes(user, wanted)
            request.state["auth"] = user
            request.state["user"] = user
            return user

        return dep

    def security_scheme(self, header: str = "X-API-Key",
                        *, description: str | None = None) -> SecurityScheme:
        return api_key(name=header, verify=self.verify,
                       description=description)


# --------------------------------------------------------------------------
# Multiple required header tokens (all must pass)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class HeaderToken:
    """One required header. ``verify`` is a callable
    credential -> identity/None (sync or async), an ApiKeyStore, or a
    set of accepted raw values (constant-time compared)."""

    name: str
    verify: Any
    scopes: tuple[str, ...] = ()  # scopes this header must carry


class MultiHeaderAuth(_Metrics):
    """Declare 1+ headers, ALL required (e.g. ``X-API-Key`` +
    ``X-Tenant-Token``). Missing/invalid any -> 401 naming the
    header (never its value). Identities land in
    ``request.state["auth:headers"]``; the merged ``User`` in
    ``state["auth"]`` carries the INTERSECTION of scopes — a caller
    is only as privileged as its weakest credential."""

    def __init__(self, headers: Iterable[HeaderToken]
                 | Mapping[str, Any]) -> None:
        super().__init__()
        if isinstance(headers, Mapping):
            headers = [HeaderToken(name, verify)
                       for name, verify in headers.items()]
        self.headers = tuple(headers)
        if not self.headers:
            raise AuthConfigError("MultiHeaderAuth needs >= 1 header")
        names = [h.name.lower() for h in self.headers]
        if len(set(names)) != len(names):
            raise AuthConfigError("duplicate header in MultiHeaderAuth")

    async def _verify_one(self, spec: HeaderToken,
                          credential: str) -> User:
        verify = spec.verify
        if isinstance(verify, ApiKeyStore):
            identity: Any = verify.verify(credential)
        elif isinstance(verify, (set, frozenset, list, tuple)):
            identity = credential if any(
                hmac.compare_digest(credential, str(allowed))
                for allowed in verify) else None
        else:
            identity = verify(credential)
            if inspect.isawaitable(identity):
                identity = await identity
        user = _coerce_user(identity, auth_method="header")
        if user is None:
            raise _unauthorized(f"invalid {spec.name} header")
        _check_scopes(user, spec.scopes)
        return user

    async def authenticate(self, request: Request) -> User:
        identities: dict[str, User] = {}
        for spec in self.headers:
            credential = request.headers.get(spec.name)
            if not credential:
                self._count("header_auth_rejected")
                raise _unauthorized(f"missing {spec.name} header")
            try:
                identities[spec.name] = await self._verify_one(
                    spec, credential)
            except (Unauthorized, Forbidden):
                self._count("header_auth_rejected")
                raise
        scope_sets = [user.scopes for user in identities.values()]
        merged = User(
            sub=next(iter(identities.values())).sub,
            scopes=frozenset.intersection(*scope_sets) if scope_sets
            else frozenset(),
            claims={name: dict(user.claims)
                    for name, user in identities.items()},
            auth_method="header")
        request.state["auth"] = merged
        request.state["user"] = merged
        request.state["auth:headers"] = identities
        self._count("header_auth_ok")
        return merged

    def dependency(self, *required_scopes: str) -> Callable[..., Any]:
        wanted = tuple(required_scopes)

        async def dep(request: Request) -> User:
            user = await self.authenticate(request)
            _check_scopes(user, wanted)
            return user

        return dep

    def middleware(self, *, exclude_paths: Iterable[str] = (),
                   required_scopes: Iterable[str] = ()) -> AuthMiddleware:
        return AuthMiddleware(self.dependency(*required_scopes),
                              exclude_paths=exclude_paths)

    def security_schemes(self) -> dict[str, SecurityScheme]:
        """One apiKey scheme per header for OpenAPI. Register each
        with add_security_scheme and require all on the route.
        NOTE (coordinator): OpenAPI list semantics are OR; darter's
        enforce loop is AND. Until app.py grows an AND form, prefer
        the dependency/middleware for enforcement and treat the
        schemes as documentation."""
        return {f"header_{spec.name.lower().replace('-', '_')}":
                api_key(name=spec.name)
                for spec in self.headers}


# --------------------------------------------------------------------------
# Signed session cookie + CSRF (double-submit, session-bound)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Session:
    sub: str
    scopes: frozenset[str]
    data: Mapping[str, Any]
    issued_at: float
    expires_at: float
    session_id: str

    def user(self) -> User:
        return User(sub=self.sub, scopes=self.scopes,
                    claims={"sub": self.sub, **dict(self.data)},
                    auth_method="session")


class SessionAuth(_Metrics):
    """Stateless signed-cookie sessions (HMAC-SHA256).

    ``secrets[0]`` signs; every secret verifies, so rotation is:
    prepend the new secret, deploy, drop the old one next deploy.
    Any worker with the same secrets verifies any session — no
    sticky sessions, no store (Fargate-safe). Revocation before
    expiry is NOT possible statelessly; keep ``max_age`` modest and
    put a denylist in your app if you need instant logout-everywhere.

    CSRF: double-submit with a session-bound token. ``issue`` sets
    the HttpOnly session cookie AND a readable CSRF cookie whose
    value is ``HMAC(secret, session_id)`` — an attacker who can set
    cookies still cannot forge a matching pair. Unsafe methods must
    echo it in ``X-CSRF-Token`` (see :meth:`middleware`)."""

    def __init__(self, secrets: str | bytes | Iterable[str | bytes], *,
                 cookie_name: str = "darter_session",
                 csrf_cookie_name: str = "darter_csrf",
                 csrf_header: str = "x-csrf-token",
                 max_age: int = 14 * 24 * 3600,
                 secure: bool = True, same_site: str = "lax",
                 path: str = "/", domain: str | None = None,
                 clock: _CLOCK = time.time) -> None:
        super().__init__()
        if isinstance(secrets, (str, bytes)):
            secrets = [secrets]
        self._secrets = [s.encode() if isinstance(s, str) else s
                         for s in secrets]
        if not self._secrets or any(len(s) < 32 for s in self._secrets):
            raise AuthConfigError(
                "session secrets must be >= 32 bytes each")
        if same_site.lower() == "none" and not secure:
            raise AuthConfigError("SameSite=None requires secure=True")
        self.cookie_name = cookie_name
        self.csrf_cookie_name = csrf_cookie_name
        self.csrf_header = csrf_header.lower()
        self.max_age = max_age
        self.secure = secure
        self.same_site = same_site
        self.path = path
        self.domain = domain
        self._clock = clock

    # -- signing ------------------------------------------------------
    def _sign(self, payload_b64: str, secret: bytes) -> str:
        mac = hmac.new(secret, f"v1.{payload_b64}".encode(),
                       hashlib.sha256).digest()
        return _b64url_encode(mac)

    def encode(self, sub: str, *, scopes: Iterable[str] = (),
               data: Mapping[str, Any] | None = None,
               max_age: int | None = None) -> tuple[str, Session]:
        now = self._clock()
        session = Session(sub=sub, scopes=frozenset(scopes),
                          data=dict(data or {}), issued_at=now,
                          expires_at=now + (max_age or self.max_age),
                          session_id=_b64url_encode(
                              _secrets.token_bytes(16)))
        payload = {"sub": sub, "scopes": sorted(session.scopes),
                   "data": session.data, "iat": now,
                   "exp": session.expires_at, "sid": session.session_id}
        raw = json.dumps(payload, separators=(",", ":")).encode()
        if len(raw) > 3072:
            raise AuthConfigError(
                "session payload too large for a cookie (>3KB); "
                "store bulk data server-side keyed by sub")
        payload_b64 = _b64url_encode(raw)
        return f"v1.{payload_b64}.{self._sign(payload_b64, self._secrets[0])}", session

    def decode(self, value: str | None) -> Session | None:
        if not value or len(value) > 4096:
            return None
        parts = value.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None
        _, payload_b64, signature = parts
        if not any(hmac.compare_digest(
                signature, self._sign(payload_b64, secret))
                for secret in self._secrets):
            self._count("session_bad_signature")
            return None
        try:
            payload = json.loads(_b64url_decode(payload_b64))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict) or not payload.get("sub"):
            return None
        if float(payload.get("exp") or 0) <= self._clock():
            self._count("session_expired")
            return None
        return Session(sub=str(payload["sub"]),
                       scopes=frozenset(payload.get("scopes") or ()),
                       data=payload.get("data") or {},
                       issued_at=float(payload.get("iat") or 0),
                       expires_at=float(payload["exp"]),
                       session_id=str(payload.get("sid") or ""))

    # -- cookies ------------------------------------------------------
    def csrf_token(self, session: Session) -> str:
        mac = hmac.new(self._secrets[0],
                       f"csrf.{session.session_id}".encode(),
                       hashlib.sha256).digest()
        return _b64url_encode(mac)

    def _csrf_valid(self, session: Session, presented: str | None) -> bool:
        if not presented:
            return False
        return any(hmac.compare_digest(
            presented,
            _b64url_encode(hmac.new(
                secret, f"csrf.{session.session_id}".encode(),
                hashlib.sha256).digest()))
            for secret in self._secrets)

    def issue(self, response: Response, sub: str, *,
              scopes: Iterable[str] = (),
              data: Mapping[str, Any] | None = None,
              max_age: int | None = None) -> Session:
        """Set session (HttpOnly) + CSRF (readable) cookies on a
        response, e.g. your login handler's. Returns the Session;
        ``csrf_token(session)`` is also embeddable in forms/JSON."""
        value, session = self.encode(sub, scopes=scopes, data=data,
                                     max_age=max_age)
        age = int(session.expires_at - self._clock())
        response.set_cookie(self.cookie_name, value, path=self.path,
                            max_age=age, domain=self.domain,
                            http_only=True, secure=self.secure,
                            same_site=self.same_site)
        response.set_cookie(self.csrf_cookie_name,
                            self.csrf_token(session), path=self.path,
                            max_age=age, domain=self.domain,
                            http_only=False, secure=self.secure,
                            same_site=self.same_site)
        self._count("session_issued")
        return session

    def clear(self, response: Response) -> None:
        for name, http_only in ((self.cookie_name, True),
                                (self.csrf_cookie_name, False)):
            response.delete_cookie(name, path=self.path,
                                   domain=self.domain,
                                   http_only=http_only,
                                   secure=self.secure,
                                   same_site=self.same_site)

    # -- request side ---------------------------------------------------
    def session_from(self, request: Request) -> Session | None:
        return self.decode(request.cookies.get(self.cookie_name))

    def require(self, request: Request) -> Session:
        session = self.session_from(request)
        if session is None:
            self._count("session_rejected")
            raise _unauthorized("authentication required")
        return session

    def verify_csrf(self, request: Request,
                    session: Session | None = None, *,
                    token: str | None = None) -> None:
        """Double-submit check: header (or explicit form ``token``)
        must equal the CSRF cookie AND be the session-bound value.
        Raises 403 problem details."""
        session = session or self.require(request)
        presented = token or request.headers.get(self.csrf_header)
        cookie = request.cookies.get(self.csrf_cookie_name)
        if not presented or not cookie \
                or not hmac.compare_digest(presented, cookie) \
                or not self._csrf_valid(session, presented):
            self._count("csrf_rejected")
            raise Forbidden("CSRF token missing or invalid",
                            extensions={"auth_error": "csrf_failed"})
        self._count("csrf_ok")

    def dependency(self, *required_scopes: str,
                   csrf: bool = False) -> Callable[..., Any]:
        """``Depends(sessions.dependency("admin", csrf=True))`` ->
        User. ``csrf=True`` also enforces double-submit on unsafe
        methods (POST/PUT/PATCH/DELETE)."""
        wanted = tuple(required_scopes)

        async def dep(request: Request) -> User:
            session = self.require(request)
            if csrf and request.method not in ("GET", "HEAD", "OPTIONS"):
                self.verify_csrf(request, session)
            user = session.user()
            _check_scopes(user, wanted)
            request.state["auth"] = user
            request.state["user"] = user
            request.state["session"] = session
            return user

        return dep

    def middleware(self, *, exclude_paths: Iterable[str] = (),
                   required_scopes: Iterable[str] = (),
                   csrf: bool = True) -> AuthMiddleware:
        return AuthMiddleware(
            self.dependency(*required_scopes, csrf=csrf),
            exclude_paths=exclude_paths)
