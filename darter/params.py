"""Header / Cookie / Query parameter markers (dead-easy injection).

    from darter import Cookie, Header

    @app.get("/me")
    async def me(x_token: str = Header(),               # X-Token, required
                 session: str | None = Cookie(default=None),
                 limit: int = Query(10, alias="n")): ...

``Annotated`` form works too: ``x_token: Annotated[str, Header()]``.
Header names default to the parameter name with ``_`` -> ``-``
(``x_token`` -> ``x-token``); cookie/query names default to the
parameter name. Pass ``alias=`` to override. Values are converted to
the annotated type (str/int/float/bool, ``Optional[...]``,
``list[...]`` comma-split); a missing required value or a failed
conversion is a 422 problem-details response naming the parameter.
An ``Optional[...]`` annotation with no default defaults to ``None``.
"""

from __future__ import annotations

from typing import Any

__all__ = ["Cookie", "Header", "Query"]


class _Required:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "REQUIRED"


REQUIRED = _Required()


class ParamMarker:
    """Base marker; ``source`` is "header" | "cookie" | "query"."""

    __slots__ = ("alias", "default", "description", "source")

    def __init__(self, source: str, default: Any = REQUIRED, *,
                 alias: str | None = None,
                 description: str | None = None) -> None:
        self.source = source
        self.default = default
        self.alias = alias
        self.description = description

    def wire_name(self, param_name: str) -> str:
        if self.alias:
            return self.alias
        if self.source == "header":
            return param_name.replace("_", "-")
        return param_name

    @property
    def required(self) -> bool:
        return isinstance(self.default, _Required)


def Header(default: Any = REQUIRED, *, alias: str | None = None,
           description: str | None = None) -> Any:
    """Inject a request header. ``Header()`` = required."""
    return ParamMarker("header", default, alias=alias,
                       description=description)


def Cookie(default: Any = REQUIRED, *, alias: str | None = None,
           description: str | None = None) -> Any:
    """Inject a cookie. ``Cookie()`` = required."""
    return ParamMarker("cookie", default, alias=alias,
                       description=description)


def Query(default: Any = REQUIRED, *, alias: str | None = None,
          description: str | None = None) -> Any:
    """Inject a query parameter (with alias/default/422 semantics)."""
    return ParamMarker("query", default, alias=alias,
                       description=description)
