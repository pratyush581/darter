"""Exceptions and exception -> response mapping.

Every error that reaches a handler is mapped to a Response here:
- HTTPError subclasses carry their own status code.
- App.error(SomeException) registers a custom handler.
- Anything unhandled becomes a 500 (or re-raises in debug mode).

Default error bodies are RFC 7807 problem details
(``application/problem+json``: type/title/status/detail/instance, plus
extensions). The legacy ``{"error": message}`` field is kept as an
extension member so existing clients keep working. Opt out per app
with ``App(problem_details=False)`` for the old plain-JSON body.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .http import Response

__all__ = [
    "BadRequest",
    "Conflict",
    "Forbidden",
    "GatewayTimeout",
    "HTTPError",
    "HTTPException",
    "MethodNotAllowed",
    "NotFound",
    "PayloadTooLarge",
    "RequestTimeout",
    "ServiceUnavailable",
    "TooManyRequests",
    "Unauthorized",
    "UnsupportedMediaType",
    "ValidationError",
]

_TITLES = {
    400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 405: "Method Not Allowed", 408: "Request Timeout",
    409: "Conflict", 410: "Gone", 413: "Payload Too Large",
    415: "Unsupported Media Type", 418: "I'm a Teapot",
    422: "Unprocessable Entity", 429: "Too Many Requests",
    500: "Internal Server Error", 502: "Bad Gateway",
    503: "Service Unavailable", 504: "Gateway Timeout",
}


class HTTPError(Exception):
    """An error that maps directly to an HTTP status.

    ``message`` becomes the problem ``detail``; ``title`` defaults to
    the status reason phrase, ``problem_type`` to ``about:blank``.
    ``extensions`` adds RFC 7807 extension members; ``errors`` is the
    validation-error list (``[{"loc": [...], "msg": ..., "type": ...}]``).
    """

    status = 500
    default_message = "Internal Server Error"

    def __init__(self, message: str | None = None, *, status: int | None = None,
                 headers: dict[str, str] | None = None,
                 title: str | None = None, detail: str | None = None,
                 problem_type: str | None = None,
                 extensions: dict[str, Any] | None = None,
                 errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message or self.default_message)
        self.message = message or self.default_message
        if status is not None:
            self.status = status
        self.headers = headers or {}
        self.title = title or _TITLES.get(self.status, self.default_message)
        self.detail = detail if detail is not None else self.message
        self.problem_type = problem_type or "about:blank"
        self.extensions = extensions or {}
        self.errors = errors


class HTTPException(HTTPError):
    """Alias kept for users coming from other frameworks."""


class BadRequest(HTTPError):
    status = 400
    default_message = "Bad Request"


class Unauthorized(HTTPError):
    status = 401
    default_message = "Unauthorized"


class Forbidden(HTTPError):
    status = 403
    default_message = "Forbidden"


class NotFound(HTTPError):
    status = 404
    default_message = "Not Found"


class MethodNotAllowed(HTTPError):
    status = 405
    default_message = "Method Not Allowed"


class RequestTimeout(HTTPError):
    status = 408
    default_message = "Request Timeout"


class Conflict(HTTPError):
    status = 409
    default_message = "Conflict"


class PayloadTooLarge(HTTPError):
    status = 413
    default_message = "Payload Too Large"


class UnsupportedMediaType(HTTPError):
    status = 415
    default_message = "Unsupported Media Type"


class ValidationError(HTTPError):
    status = 422
    default_message = "Validation Error"


class TooManyRequests(HTTPError):
    status = 429
    default_message = "Too Many Requests"


class ServiceUnavailable(HTTPError):
    status = 503
    default_message = "Service Unavailable"


class GatewayTimeout(HTTPError):
    status = 504
    default_message = "Gateway Timeout"


def problem_body(status: int, *, title: str | None = None,
                 detail: str | None = None, instance: str | None = None,
                 problem_type: str = "about:blank",
                 extensions: dict[str, Any] | None = None,
                 errors: list[dict[str, Any]] | None = None,
                 ) -> dict[str, Any]:
    """RFC 7807 body. ``error`` mirrors detail for legacy clients."""
    body: dict[str, Any] = {
        "type": problem_type,
        "title": title or _TITLES.get(status, "Error"),
        "status": status,
    }
    if detail is not None:
        body["detail"] = detail
        body["error"] = detail
    if instance is not None:
        body["instance"] = instance
    if errors:
        body["errors"] = errors
    for key, value in (extensions or {}).items():
        body.setdefault(key, value)
    return body


def error_response(status: int, message: str,
                   headers: dict[str, str] | None = None, *,
                   problem: bool = True,
                   instance: str | None = None) -> Response:
    """Build the default error body. Imported lazily to avoid a cycle."""
    from .http import Response

    if not problem:
        return Response.json({"error": message}, status=status,
                             headers=headers)
    return Response.json(
        problem_body(status, detail=message, instance=instance),
        status=status, headers=headers,
        content_type="application/problem+json")


def default_error_handler(exc: HTTPError, *, problem: bool = True,
                          instance: str | None = None) -> Response:
    from .http import Response

    if not problem:
        return error_response(exc.status, exc.message, exc.headers,
                              problem=False)
    return Response.json(
        problem_body(exc.status, title=exc.title, detail=exc.detail,
                     instance=instance, problem_type=exc.problem_type,
                     extensions=exc.extensions, errors=exc.errors),
        status=exc.status, headers=exc.headers,
        content_type="application/problem+json")


class ErrorHandlerRegistry:
    """Maps exception types to handlers, most specific match wins (MRO walk)."""

    def __init__(self) -> None:
        self._handlers: dict[type[BaseException], Callable[[Any], Any]] = {}

    def register(self, exc_type: type[BaseException],
                 handler: Callable[[Any], Any]) -> None:
        self._handlers[exc_type] = handler

    def handler_for(self, exc: BaseException) -> Callable[[Any], Any] | None:
        for klass in type(exc).__mro__:
            handler = self._handlers.get(klass)
            if handler is not None:
                return handler
        return None
