"""Template rendering hook — Jinja2 if installed, never a hard dep.

    app = darter.App(templates="templates/")     # Jinja2 FileSystemLoader
    # or: app.set_templates(my_engine)

    @app.get("/")
    async def index(request):
        return app.render("index.html", {"user": "Ada"}, request=request)

An engine may be: a directory path (Jinja2, autoescape on for
.html/.htm/.xml), a Jinja2 ``Environment`` (anything with
``get_template(name).render(context)``), an object with
``render(name, context) -> str``, or a plain callable
``(name, context) -> str``. Rendering is synchronous: a large template
blocks the loop for its render time, like any sync handler code.
"""

from __future__ import annotations

import os
from typing import Any

__all__ = ["Templates"]


class Templates:
    """Wraps a template engine/directory behind render(name, context)."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._jinja_env: Any = None
        if isinstance(engine, (str, os.PathLike)):
            self._directory: str | None = os.fspath(engine)
        else:
            self._directory = None

    def _environment(self) -> Any:
        if self._jinja_env is None:
            try:
                import jinja2
            except ImportError as exc:
                raise RuntimeError(
                    "templates directory given but Jinja2 is not "
                    "installed: pip install 'darter[templates]' "
                    "(or pass your own engine to App(templates=...))"
                ) from exc
            assert self._directory is not None
            self._jinja_env = jinja2.Environment(
                loader=jinja2.FileSystemLoader(self._directory),
                autoescape=jinja2.select_autoescape(
                    enabled_extensions=("html", "htm", "xml")))
        return self._jinja_env

    def render(self, name: str, context: dict[str, Any]) -> str:
        if self._directory is not None:
            return str(self._environment().get_template(name)
                       .render(context))
        engine = self._engine
        if hasattr(engine, "get_template"):
            return str(engine.get_template(name).render(context))
        if hasattr(engine, "render"):
            return str(engine.render(name, context))
        if callable(engine):
            return str(engine(name, context))
        raise TypeError(
            "templates engine must be a directory, a Jinja2 "
            "Environment, an object with render(name, context), or a "
            f"callable; got {type(engine).__name__}")
