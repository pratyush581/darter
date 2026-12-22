"""Routing: path params, method tables, custom methods, 404/405 resolution.

Route syntax: literal segments plus `{name}` captures, e.g.
"/users/{user_id}/posts/{post_id}".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .errors import BadRequest

__all__ = ["Route", "Router", "convert_param"]

_PARAM = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_TOKEN = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


class _Param:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover
        return f"<param {self.name}>"


@dataclass
class Route:
    path: str
    method: str
    handler: Callable[..., Any]
    websocket: bool = False
    stream_body: bool = False
    max_size: Optional[int] = None              # upload size cap, bytes
    allowed_types: Optional[list[str]] = None   # upload type allowlist
    name: Optional[str] = None
    params: list[str] = field(default_factory=list)
    segments: list[Any] = field(default_factory=list)

    def matches(self, path: str) -> Optional[dict[str, str]]:
        parts = path.split("/") if path.startswith("/") else ["", path]
        expected = self.segments
        if len(parts) != len(expected):
            return None
        captured: dict[str, str] = {}
        for pattern, actual in zip(expected, parts):
            if isinstance(pattern, _Param):
                if not actual:
                    return None
                captured[pattern.name] = actual
            elif pattern != actual:
                return None
        return captured


class Router:
    """Holds all routes. `resolve` returns the match or the allowed methods."""

    def __init__(self) -> None:
        self.routes: list[Route] = []

    # -- registration ------------------------------------------------------
    def add(self, path: str, method: str, handler: Callable[..., Any], *,
            websocket: bool = False, stream_body: bool = False,
            max_size: Optional[int] = None, allowed_types: Optional[list[str]] = None,
            name: Optional[str] = None) -> Route:
        method = method.upper()
        if not _TOKEN.match(method):
            raise ValueError(f"invalid HTTP method: {method!r}")
        route = Route(path=path, method=method, handler=handler, websocket=websocket,
                      stream_body=stream_body, max_size=max_size,
                      allowed_types=allowed_types, name=name)
        route.segments = _compile_path(path)
        route.params = [seg.name for seg in route.segments if isinstance(seg, _Param)]
        self.routes.append(route)
        return route

    def url_for(self, name: str, **params: Any) -> str:
        for route in self.routes:
            if route.name == name:
                url = route.path
                for key, value in params.items():
                    url = url.replace("{" + key + "}", str(value))
                return url
        raise KeyError(f"no route named {name!r}")

    # -- resolution --------------------------------------------------------
    def resolve(self, method: str, path: str) -> tuple[Optional[Route],
                                                       Optional[dict[str, str]],
                                                       list[str]]:
        """Return (route, captured_params, allowed_methods). HEAD falls back to GET."""
        wanted = method.upper()
        head_fallback: Optional[tuple[Route, dict[str, str]]] = None
        allowed: list[str] = []
        seen: set[str] = set()
        for route in self.routes:
            params = route.matches(path)
            if params is None:
                continue
            if route.method not in seen:
                seen.add(route.method)
                allowed.append(route.method)
            if wanted == "OPTIONS":
                continue
            if route.method == wanted:
                return route, params, allowed
            if wanted == "HEAD" and route.method == "GET" and head_fallback is None:
                head_fallback = (route, params)
        if wanted == "HEAD" and head_fallback is not None:
            return head_fallback[0], head_fallback[1], allowed
        return None, None, allowed


def _compile_path(path: str) -> list[Any]:
    if not path.startswith("/"):
        raise ValueError(f"route path must start with '/': {path!r}")
    raw = path.split("/")
    segments: list[Any] = []
    for part in raw:
        match = _PARAM.fullmatch(part)
        if match:
            segments.append(_Param(match.group(1)))
        else:
            segments.append(part)
    return segments


def convert_param(value: str, annotation: Any) -> Any:
    """Coerce a captured path segment per the handler's type hint."""
    if annotation in (str, Any, type(None), None):
        return value
    try:
        if annotation is int:
            return int(value)
        if annotation is float:
            return float(value)
        if annotation is bool:
            lowered = value.lower()
            if lowered in ("true", "1", "yes", "on"):
                return True
            if lowered in ("false", "0", "no", "off"):
                return False
            raise ValueError(value)
    except (TypeError, ValueError) as exc:
        raise BadRequest(f"invalid value for path parameter: {value!r}") from exc
    return value
