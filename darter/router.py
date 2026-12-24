"""Routing: path params, method tables, custom methods, 404/405 resolution.

Route syntax: literal segments plus `{name}` captures, e.g.
"/users/{user_id}/posts/{post_id}", and a final catch-all
`{name:path}` capturing the remaining path (possibly empty, slashes
included), e.g. "/static/{file_path:path}". Literal and single-segment
param routes beat a catch-all for the same path.

Lookup mirrors the Rust router: literal-only routes in a hash map keyed
by (method, path), param routes in a segment trie (literal child first,
param fallback with backtracking) — O(segments), not O(routes). Every
route gets a stable `id` (registration order); the Rust engine returns
that id and Python dispatch uses it directly without re-routing. A
literal route beats a param route for the same path.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .errors import BadRequest

__all__ = ["Route", "Router", "convert_param"]

_PARAM = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_CATCHALL = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*):path\}")
_TOKEN = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


class _Param:
    __slots__ = ("catchall", "name")

    def __init__(self, name: str, catchall: bool = False) -> None:
        self.name = name
        self.catchall = catchall

    def __repr__(self) -> str:  # pragma: no cover
        return f"<param {self.name}>"


@dataclass
class Route:
    path: str
    method: str
    handler: Callable[..., Any] | None
    # Registration order; identical on the Python and Rust routers.
    id: int = -1
    # (status, headers, body) for static/cached fast-path routes, served
    # without calling a handler (in Rust, without crossing into Python).
    static: tuple[int, list[tuple[str, str]], bytes] | None = None
    websocket: bool = False
    stream_body: bool = False
    max_size: int | None = None              # upload size cap, bytes
    allowed_types: list[str] | None = None   # upload type allowlist
    name: str | None = None
    params: list[str] = field(default_factory=list)
    segments: list[Any] = field(default_factory=list)
    # Handler call plan, built once at registration by App (see app.py);
    # opaque here so the router does not depend on the app/DI layer.
    call_plan: Any = field(default=None, repr=False, compare=False)
    # OpenAPI metadata from route options (tags/summary/status_code).
    tags: list[str] | None = None
    summary: str | None = None
    status_code: int | None = None
    sse: bool = False
    # Handler has no await and a simple call plan: Rust engine may
    # drive it synchronously on the tokio thread (no loop wakeup).
    fast_sync: bool = False
    # Battle-ready route options (Phase 4B): per-route handler timeout
    # (seconds), per-route body cap (bytes), security requirement spec.
    timeout: float | None = None
    max_body: int | None = None
    security: Any = None
    # Handler awaits only buffered-body request calls (json/text/form):
    # Rust engine may start dispatch synchronously on the tokio thread
    # and resume on the handler loop only if it actually suspends.
    sync_drive: bool = False

    def matches(self, path: str,
                parts: list[str] | None = None) -> dict[str, str] | None:
        if parts is None:
            parts = path.split("/") if path.startswith("/") else ["", path]
        expected = self.segments
        captured: dict[str, str] = {}
        for index, pattern in enumerate(expected):
            if isinstance(pattern, _Param) and pattern.catchall:
                captured[pattern.name] = "/".join(parts[index:])
                return captured
            if index >= len(parts):
                return None
            actual = parts[index]
            if isinstance(pattern, _Param):
                if not actual:
                    return None
                captured[pattern.name] = actual
            elif pattern != actual:
                return None
        if len(parts) != len(expected):
            return None
        return captured


class _Node:
    __slots__ = ("catchall", "literal", "param", "terminal")

    def __init__(self) -> None:
        self.literal: dict[str, _Node] = {}
        self.param: _Node | None = None
        self.terminal: list[Route] = []
        self.catchall: list[Route] = []

    def insert(self, segments: list[Any], route: Route) -> None:
        if not segments:
            self.terminal.append(route)
            return
        seg = segments[0]
        if isinstance(seg, _Param) and seg.catchall:
            self.catchall.append(route)
        elif isinstance(seg, _Param):
            if self.param is None:
                self.param = _Node()
            self.param.insert(segments[1:], route)
        else:
            self.literal.setdefault(seg, _Node()).insert(segments[1:], route)

    def collect(self, parts: list[str], captures: list[str],
                out: list[tuple[Route, list[str]]]) -> None:
        if not parts:
            for route in self.terminal:
                out.append((route, list(captures)))
            for route in self.catchall:
                out.append((route, [*captures, ""]))
            return
        child = self.literal.get(parts[0])
        if child is not None:
            child.collect(parts[1:], captures, out)
        if parts[0] and self.param is not None:
            captures.append(parts[0])
            self.param.collect(parts[1:], captures, out)
            captures.pop()
        # Catch-all last: literal/param matches deeper in the trie win.
        for route in self.catchall:
            out.append((route, [*captures, "/".join(parts)]))


class Router:
    """Holds all routes. `resolve` returns the match or the allowed methods."""

    def __init__(self) -> None:
        self.routes: list[Route] = []
        self._static_map: dict[tuple[str, str], Route] = {}
        self._static_by_path: dict[str, list[Route]] = {}
        self._trie = _Node()

    # -- registration ------------------------------------------------------
    def add(self, path: str, method: str, handler: Callable[..., Any] | None, *,
            websocket: bool = False, stream_body: bool = False,
            max_size: int | None = None, allowed_types: list[str] | None = None,
            name: str | None = None,
            timeout: float | None = None, max_body: int | None = None,
            security: Any = None,
            static: tuple[int, list[tuple[str, str]], bytes] | None = None) -> Route:
        method = method.upper()
        if not _TOKEN.match(method):
            raise ValueError(f"invalid HTTP method: {method!r}")
        route = Route(path=path, method=method, handler=handler, websocket=websocket,
                      stream_body=stream_body, max_size=max_size,
                      allowed_types=allowed_types, name=name, static=static,
                      timeout=timeout, max_body=max_body, security=security,
                      id=len(self.routes))
        route.segments = _compile_path(path)
        route.params = [seg.name for seg in route.segments if isinstance(seg, _Param)]
        self.routes.append(route)
        if route.params:
            self._trie.insert(route.segments, route)
        else:
            self._static_map.setdefault((method, path), route)
            self._static_by_path.setdefault(path, []).append(route)
        return route

    def url_for(self, name: str, **params: Any) -> str:
        for route in self.routes:
            if route.name == name:
                url = route.path
                for key, value in params.items():
                    url = url.replace("{" + key + ":path}", str(value))
                    url = url.replace("{" + key + "}", str(value))
                return url
        raise KeyError(f"no route named {name!r}")

    # -- resolution --------------------------------------------------------
    def resolve(self, method: str, path: str) -> tuple[Route | None,
                                                       dict[str, str] | None,
                                                       list[str]]:
        """Return (route, captured_params, allowed_methods). HEAD falls back to GET.

        A handler registered for OPTIONS resolves like any other method;
        callers synthesize an automatic OPTIONS response only when this
        returns no route (but some allowed methods).
        """
        wanted = method.upper()
        candidates: list[tuple[Route, list[str]]] = []
        literal = self._static_map.get((wanted, path))
        if literal is not None:
            candidates.append((literal, []))
        if wanted == "HEAD":
            literal_get = self._static_map.get(("GET", path))
            if literal_get is not None:
                candidates.append((literal_get, []))
        parts = path.split("/") if path.startswith("/") else ["", path]
        trie_hits: list[tuple[Route, list[str]]] = []
        self._trie.collect(parts, [], trie_hits)
        candidates.extend(trie_hits)

        for route, captures in candidates:
            if route.method == wanted:
                return route, dict(zip(route.params, captures)), []
        if wanted == "HEAD":
            for route, captures in candidates:
                if route.method == "GET" and not route.websocket:
                    return route, dict(zip(route.params, captures)), []

        allowed: list[str] = []
        for route in self._static_by_path.get(path, []):
            if route.method not in allowed:
                allowed.append(route.method)
        for route, _captures in trie_hits:
            if route.method not in allowed:
                allowed.append(route.method)
        return None, None, allowed


def _compile_path(path: str) -> list[Any]:
    if not path.startswith("/"):
        raise ValueError(f"route path must start with '/': {path!r}")
    raw = path.split("/")
    segments: list[Any] = []
    for index, part in enumerate(raw):
        catchall = _CATCHALL.fullmatch(part)
        if catchall:
            if index != len(raw) - 1:
                raise ValueError(
                    f"catch-all {{{catchall.group(1)}:path}} must be "
                    f"the final segment: {path!r}")
            segments.append(_Param(catchall.group(1), catchall=True))
            continue
        match = _PARAM.fullmatch(part)
        if match:
            segments.append(_Param(match.group(1)))
        elif part.startswith("{") and part.endswith("}") and ":" in part:
            raise ValueError(
                f"unknown path converter in {part!r} "
                "(only {name} and {name:path} are supported)")
        else:
            segments.append(part)
    return segments


_STRING_TYPES: dict[str, Any] = {
    "str": str, "int": int, "float": float, "bool": bool, "Any": Any,
}


def convert_param(value: str, annotation: Any) -> Any:
    """Coerce a captured path segment per the handler's type hint.

    Annotations may still be strings (``from __future__ import annotations``
    in user code, unresolvable by get_type_hints) or ``Optional[int]``-style
    unions; both are unwrapped here.
    """
    if isinstance(annotation, str):
        annotation = _STRING_TYPES.get(annotation.strip().strip("'\""), annotation)
    else:
        # Optional[X] / X | None -> X (single non-None arm only)
        args = [a for a in getattr(annotation, "__args__", ()) if a is not type(None)]
        if len(args) == 1 and len(getattr(annotation, "__args__", ())) > 1:
            return convert_param(value, args[0])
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
