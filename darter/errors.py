"""Exceptions and exception -> response mapping.

Every error that reaches a handler is mapped to a Response here:
- HTTPError subclasses carry their own status code.
- App.error(SomeException) registers a custom handler.
- Anything unhandled becomes a 500 (or re-raises in debug mode).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

__all__ = [
    "HTTPError",
    "BadRequest",
    "Unauthorized",
    "Forbidden",
    "NotFound",
    "MethodNotAllowed",
    "RequestTimeout",
    "PayloadTooLarge",
    "UnsupportedMediaType",
    "ServiceUnavailable",
    "HTTPException",
]


class HTTPError(Exception):
    """An error that maps directly to an HTTP status."""

    status = 500
    default_message = "Internal Server Error"

    def __init__(self, message: Optional[str] = None, *, status: Optional[int] = None,
                 headers: Optional[dict[str, str]] = None) -> None:
        super().__init__(message or self.default_message)
        self.message = message or self.default_message
        if status is not None:
            self.status = status
        self.headers = headers or {}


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


class PayloadTooLarge(HTTPError):
    status = 413
    default_message = "Payload Too Large"


class UnsupportedMediaType(HTTPError):
    status = 415
    default_message = "Unsupported Media Type"


class ServiceUnavailable(HTTPError):
    status = 503
    default_message = "Service Unavailable"


def error_response(status: int, message: str, headers: Any = None) -> "Any":  # Response
    """Build the default JSON error body. Imported lazily to avoid a cycle."""
    from .http import Response  # noqa: PLC0415

    return Response.json({"error": message}, status=status, headers=headers)


def default_error_handler(exc: HTTPError) -> "Any":
    return error_response(exc.status, exc.message, exc.headers)


class ErrorHandlerRegistry:
    """Maps exception types to handlers, most specific match wins (MRO walk)."""

    def __init__(self) -> None:
        self._handlers: dict[type, Callable[[Exception], Any]] = {}

    def register(self, exc_type: type, handler: Callable[[Exception], Any]) -> None:
        self._handlers[exc_type] = handler

    def handler_for(self, exc: Exception) -> Optional[Callable[[Exception], Any]]:
        for klass in type(exc).__mro__:
            handler = self._handlers.get(klass)
            if handler is not None:
                return handler
        return None
