"""OpenAPI security schemes + optional enforcement.

Declare once, require per route (or globally); the scheme lands in
``components.securitySchemes`` so Swagger UI shows its Authorize
button, and the requirement lands on the operation:

    from darter import bearer

    app.add_security_scheme("bearer", bearer(verify=check_token))

    @app.get("/me", security="bearer")
    async def me(request): return {"user": request.state["auth"]}

Enforcement is opt-in per scheme: with a ``verify`` callable the
credential is extracted (apiKey header/query/cookie, or
``Authorization: Bearer ...`` for bearer/oauth2), ``verify`` is called
with the credential (or ``(credential, request)`` if it takes two
arguments; sync or async), a falsy return or a raised exception is a
401 problem-details response, and a truthy return is stored as
``request.state["auth"]`` (and ``request.state["auth:<name>"]``).
Without ``verify`` the scheme is documentation-only: it appears in
OpenAPI/Swagger but nothing is enforced — enforce in a dependency
instead if you prefer (a scheme object is itself a Depends factory
returning the verified identity).
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any

from .errors import Unauthorized
from .http import Request

__all__ = [
    "SecurityScheme",
    "api_key",
    "api_key_dependency",
    "bearer",
    "bearer_dependency",
    "oauth2",
]


@dataclass(eq=False)
class SecurityScheme:
    kind: str  # "apiKey" | "http" | "oauth2"
    name: str = "X-API-Key"          # apiKey parameter name
    in_: str = "header"              # apiKey location
    scheme: str = "bearer"           # http scheme
    bearer_format: str | None = None
    flows: dict[str, Any] = field(default_factory=dict)
    description: str | None = None
    verify: Any = None

    def to_openapi(self) -> dict[str, Any]:
        if self.kind == "apiKey":
            out: dict[str, Any] = {"type": "apiKey", "name": self.name,
                                   "in": self.in_}
        elif self.kind == "oauth2":
            out = {"type": "oauth2", "flows": self.flows}
        else:
            out = {"type": "http", "scheme": self.scheme}
            if self.bearer_format:
                out["bearerFormat"] = self.bearer_format
        if self.description:
            out["description"] = self.description
        return out

    def extract(self, request: Request) -> str | None:
        if self.kind == "apiKey":
            if self.in_ == "query":
                return request.query.get(self.name)
            if self.in_ == "cookie":
                return request.cookies.get(self.name)
            return request.headers.get(self.name)
        header = request.headers.get("authorization") or ""
        prefix = f"{self.scheme} "
        if header.lower().startswith(prefix.lower()):
            return header[len(prefix):].strip() or None
        return None

    def _challenge(self) -> dict[str, str]:
        if self.kind in ("http", "oauth2"):
            return {"www-authenticate":
                    f'{self.scheme.capitalize()} realm="darter"'}
        return {}

    async def enforce(self, request: Request, scheme_name: str) -> Any:
        """Verify the credential; returns the identity (or None when the
        scheme is documentation-only). Raises 401 on failure."""
        if self.verify is None:
            return None
        credential = self.extract(request)
        if not credential:
            raise Unauthorized("missing credentials",
                               headers=self._challenge())
        try:
            if _takes_two_args(self.verify):
                result = self.verify(credential, request)
            else:
                result = self.verify(credential)
            if inspect.isawaitable(result):
                result = await result
        except Unauthorized:
            raise
        except Exception as exc:  # noqa: BLE001 - verify boundary
            raise Unauthorized("invalid credentials",
                               headers=self._challenge()) from exc
        if not result:
            raise Unauthorized("invalid credentials",
                               headers=self._challenge())
        request.state["auth"] = result
        request.state[f"auth:{scheme_name}"] = result
        return result

    async def __call__(self, request: Request) -> Any:
        """Depends(scheme) form: returns the verified identity (or the
        raw credential for a documentation-only scheme)."""
        if self.verify is None:
            return self.extract(request)
        return await self.enforce(request, "dependency")


def _takes_two_args(fn: Any) -> bool:
    try:
        params = [p for p in inspect.signature(fn).parameters.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2


def api_key(name: str = "X-API-Key", in_: str = "header", *,
            verify: Any = None,
            description: str | None = None) -> SecurityScheme:
    if in_ not in ("header", "query", "cookie"):
        raise ValueError(f"apiKey in_ must be header/query/cookie: {in_!r}")
    return SecurityScheme(kind="apiKey", name=name, in_=in_, verify=verify,
                          description=description)


def bearer(*, verify: Any = None, bearer_format: str | None = "JWT",
           description: str | None = None) -> SecurityScheme:
    return SecurityScheme(kind="http", scheme="bearer",
                          bearer_format=bearer_format, verify=verify,
                          description=description)


def oauth2(*, authorization_url: str | None = None,
           token_url: str | None = None,
           scopes: dict[str, str] | None = None,
           flows: dict[str, Any] | None = None,
           verify: Any = None,
           description: str | None = None) -> SecurityScheme:
    """OAuth2 scheme. The bearer token is what ``verify`` receives;
    darter does not run the OAuth dance itself. With no explicit
    ``flows``, an authorization-code flow is built from the URLs."""
    if flows is None:
        flow: dict[str, Any] = {"scopes": scopes or {}}
        if authorization_url:
            flow["authorizationUrl"] = authorization_url
        if token_url:
            flow["tokenUrl"] = token_url
        flows = {"authorizationCode": flow}
    return SecurityScheme(kind="oauth2", scheme="bearer", flows=flows,
                          verify=verify, description=description)


def normalize_security(spec: Any) -> list[tuple[str, list[str]]]:
    """Route/global security spec -> [(scheme_name, scopes), ...].

    Accepts "name", ["a", "b"] (both required), {"a": ["read"]}, or a
    list mixing strings and such dicts.
    """
    if spec is None:
        return []
    if isinstance(spec, str):
        return [(spec, [])]
    if isinstance(spec, dict):
        return [(name, list(scopes or []))
                for name, scopes in spec.items()]
    out: list[tuple[str, list[str]]] = []
    for item in spec:
        out.extend(normalize_security(item))
    return out


def _keys_verify(allowed: Any) -> Any:
    """verify callable checking membership with constant-time compare;
    the credential itself is the identity."""
    import hmac

    allowed_set = {str(key) for key in allowed}

    def verify(credential: str) -> Any:
        for key in allowed_set:
            if hmac.compare_digest(credential, key):
                return credential
        return None

    return verify


def api_key_dependency(verify: Any = None, *, keys: Any = None,
                       name: str = "X-API-Key",
                       in_: str = "header") -> SecurityScheme:
    """Depends-ready API-key auth (the scheme object is the factory):

        @app.get("/me")
        async def me(identity=Depends(api_key_dependency(keys={KEY}))):
            ...

    ``verify`` (sync/async, credential -> identity) or ``keys`` (an
    iterable of accepted keys, constant-time compared). With neither,
    the raw credential (or None) is injected without enforcement.
    Missing/invalid credentials are a 401 problem response. For
    OpenAPI documentation use add_security_scheme(api_key(...))."""
    if verify is not None and keys is not None:
        raise ValueError("pass verify or keys, not both")
    if keys is not None:
        verify = _keys_verify(keys)
    return api_key(name, in_, verify=verify)


def bearer_dependency(verify: Any = None, *,
                      tokens: Any = None) -> SecurityScheme:
    """Depends-ready ``Authorization: Bearer <token>`` auth:

        async def me(user=Depends(bearer_dependency(verify=check_jwt))):
            ...

    ``verify`` (sync/async, token -> identity) or ``tokens`` (accepted
    token set, constant-time compared). 401 problem on missing/invalid.
    For OpenAPI documentation use add_security_scheme(bearer(...))."""
    if verify is not None and tokens is not None:
        raise ValueError("pass verify or tokens, not both")
    if tokens is not None:
        verify = _keys_verify(tokens)
    return bearer(verify=verify)
