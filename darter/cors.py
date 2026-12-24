"""Built-in CORS (no middleware class to write).

    app.add_cors(origins=["https://example.com"], credentials=True)
    app = App(cors=True)                      # allow any origin
    app = App(cors={"origins": ["https://example.com"], "max_age": 3600})

Preflight (OPTIONS + Origin + Access-Control-Request-Method) is
answered by the framework on both engines; actual responses (including
error responses) get Access-Control-Allow-Origin and a correct
``Vary: Origin``. With ``credentials=True`` the request origin is
reflected instead of ``*`` (browsers reject ``*`` with credentials).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .errors import BadRequest
from .http import Request, Response

__all__ = ["CORSConfig", "make_cors"]

_DEFAULT_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS",
                    "HEAD"]


@dataclass
class CORSConfig:
    origins: list[str] = field(default_factory=lambda: ["*"])
    methods: list[str] = field(default_factory=lambda: list(_DEFAULT_METHODS))
    headers: list[str] = field(default_factory=lambda: ["*"])
    expose_headers: list[str] = field(default_factory=list)
    credentials: bool = False
    max_age: int | None = 600
    origin_regex: str | None = None

    def allowed_origin(self, origin: str) -> str | None:
        """Value for Access-Control-Allow-Origin, or None if denied."""
        if origin in self.origins:
            return origin
        if self.origin_regex and re.fullmatch(self.origin_regex, origin):
            return origin
        if "*" in self.origins:
            # Never "*" with credentials: reflect the origin instead.
            return origin if self.credentials else "*"
        return None


def make_cors(origins: Any = "*", *, methods: Any = None,
              headers: Any = None, expose_headers: Any = None,
              credentials: bool = False, max_age: int | None = 600,
              origin_regex: str | None = None) -> CORSConfig:
    def _list(value: Any, default: list[str]) -> list[str]:
        if value is None:
            return list(default)
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value]

    return CORSConfig(
        origins=_list(origins, ["*"]),
        methods=[m.upper() for m in _list(methods, _DEFAULT_METHODS)],
        headers=_list(headers, ["*"]),
        expose_headers=_list(expose_headers, []),
        credentials=bool(credentials),
        max_age=max_age,
        origin_regex=origin_regex,
    )


def cors_from_arg(arg: Any) -> CORSConfig | None:
    """Normalize App(cors=...): None/False off, True allow-all, dict kwargs,
    or a ready CORSConfig."""
    if arg is None or arg is False:
        return None
    if arg is True:
        return make_cors()
    if isinstance(arg, CORSConfig):
        return arg
    if isinstance(arg, dict):
        return make_cors(**arg)
    if isinstance(arg, (list, tuple)):
        return make_cors(origins=list(arg))
    raise TypeError(f"cors must be bool, dict, list or CORSConfig, got {arg!r}")


def is_preflight(request: Request) -> bool:
    return (request.method == "OPTIONS"
            and request.headers.get("origin") is not None
            and request.headers.get("access-control-request-method")
            is not None)


def _set_header(response: Response, name: str, value: str) -> None:
    low = name.lower()
    response.headers = [(k, v) for k, v in response.headers
                        if k.lower() != low]
    response.headers.append((name, value))


def _add_vary(response: Response, *values: str) -> None:
    existing = response.header("vary")
    parts = [p.strip() for p in existing.split(",")] if existing else []
    for value in values:
        if value not in parts:
            parts.append(value)
    _set_header(response, "vary", ", ".join(parts))


def apply_cors(config: CORSConfig, request: Request,
               response: Response) -> Response:
    """Add CORS headers to an actual (non-preflight) response."""
    origin = request.headers.get("origin")
    if origin is None:
        return response
    _add_vary(response, "Origin")
    allowed = config.allowed_origin(origin)
    if allowed is None:
        return response
    _set_header(response, "access-control-allow-origin", allowed)
    if config.credentials:
        _set_header(response, "access-control-allow-credentials", "true")
    if config.expose_headers:
        _set_header(response, "access-control-expose-headers",
                    ", ".join(config.expose_headers))
    return response


def preflight_response(config: CORSConfig, request: Request) -> Response:
    """Answer a preflight request (204), or 400 when the origin, method
    or a requested header is not allowed."""
    origin = request.headers.get("origin") or ""
    allowed = config.allowed_origin(origin)
    if allowed is None:
        raise BadRequest(f"CORS origin not allowed: {origin}")
    requested_method = (
        request.headers.get("access-control-request-method") or "").upper()
    if "*" not in config.methods and requested_method not in config.methods:
        raise BadRequest(f"CORS method not allowed: {requested_method}")
    requested_headers = [
        h.strip() for h in (
            request.headers.get("access-control-request-headers")
            or "").split(",") if h.strip()]
    if "*" not in config.headers:
        allowed_lower = {h.lower() for h in config.headers}
        denied = [h for h in requested_headers
                  if h.lower() not in allowed_lower]
        if denied:
            raise BadRequest(
                f"CORS headers not allowed: {', '.join(denied)}")
    response = Response.empty(204)
    _set_header(response, "access-control-allow-origin", allowed)
    methods = (requested_method if "*" in config.methods
               else ", ".join(config.methods))
    _set_header(response, "access-control-allow-methods", methods)
    if requested_headers:
        headers_value = (", ".join(requested_headers)
                         if "*" in config.headers
                         else ", ".join(config.headers))
        _set_header(response, "access-control-allow-headers", headers_value)
    if config.credentials:
        _set_header(response, "access-control-allow-credentials", "true")
    if config.max_age is not None:
        _set_header(response, "access-control-max-age", str(config.max_age))
    _add_vary(response, "Origin", "Access-Control-Request-Method",
              "Access-Control-Request-Headers")
    return response
