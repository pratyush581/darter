"""Automatic OpenAPI 3.1 schema generation + Swagger UI / ReDoc pages.

Security schemes declared with app.add_security_scheme land in
components.securitySchemes (Swagger UI Authorize button); per-route
security= and App(security=) land on operations / the document root.
Header()/Cookie()/Query() parameters appear with their real location.
Error responses use the RFC 7807 Problem schema
(application/problem+json) unless problem_details=False.

Generated from the route table at serve time: paths, methods, path and
query parameters (types from handler annotations), request-body schema
where inferable (dataclass / TypedDict / pydantic / msgspec Struct
parameter, or multipart for upload routes), response schema from the
return annotation, tags/summary from route options or docstrings.

Honest scope: this is schema *generation* only. Darter does not enforce
request-body validation against the schema (handlers still validate
``await request.json()`` themselves); the schema describes the API, it
does not police it. Websocket routes are excluded (OpenAPI has no
websocket operations); static/health routes are included.
"""

from __future__ import annotations

import dataclasses
import enum
import inspect
import re
import typing
from typing import Any

__all__ = ["generate_openapi", "redoc_html", "swagger_html"]

_PRIMITIVES: dict[Any, dict[str, Any]] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
    bytes: {"type": "string", "format": "binary"},
}
_STRING_TYPES: dict[str, Any] = {
    "str": str, "int": int, "float": float, "bool": bool, "bytes": bytes,
    "dict": dict, "list": list,
}
_BODY_NAMES = {"body", "payload", "data", "input", "request_body"}


def _is_union(annotation: Any) -> bool:
    return typing.get_origin(annotation) is typing.Union or (
        isinstance(annotation, type) is False
        and type(annotation).__name__ == "UnionType")


def schema_for(annotation: Any, components: dict[str, Any]) -> dict[str, Any]:
    """JSON Schema for a Python annotation; {} when not inferable."""
    if annotation is inspect.Parameter.empty or annotation is typing.Any:
        return {}
    if isinstance(annotation, str):
        annotation = _STRING_TYPES.get(
            annotation.strip().strip("'\""), annotation)
        if isinstance(annotation, str):
            return {}
    if annotation in _PRIMITIVES:
        return dict(_PRIMITIVES[annotation])
    if annotation is dict:
        return {"type": "object"}
    if annotation in (list, tuple, set):
        return {"type": "array", "items": {}}
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if _is_union(annotation):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            schema = schema_for(non_none[0], components)
            if len(non_none) < len(args):
                schema = {"anyOf": [schema, {"type": "null"}]}
            return schema
        return {"anyOf": [schema_for(a, components) for a in args]}
    if origin in (list, tuple, set, frozenset):
        item = schema_for(args[0], components) if args else {}
        return {"type": "array", "items": item}
    if origin is dict:
        value = schema_for(args[1], components) if len(args) == 2 else {}
        return {"type": "object", "additionalProperties": value}
    if isinstance(annotation, type):
        if issubclass(annotation, enum.Enum):
            values = [member.value for member in annotation]
            kind = "integer" if values and all(
                isinstance(v, int) for v in values) else "string"
            return {"type": kind, "enum": values}
        name = annotation.__name__
        if name in ("datetime",):
            return {"type": "string", "format": "date-time"}
        if name == "date":
            return {"type": "string", "format": "date"}
        if name == "UUID":
            return {"type": "string", "format": "uuid"}
        # Named models become components, referenced by $ref.
        model = _model_schema(annotation, components)
        if model is not None:
            if name not in components:
                components[name] = model
            return {"$ref": f"#/components/schemas/{name}"}
    return {}


def _model_schema(cls: type, components: dict[str, Any]) -> dict[str, Any] | None:
    # pydantic v2 / v1, when present (not a darter dependency).
    for attr in ("model_json_schema", "schema"):
        method = getattr(cls, attr, None)
        if callable(method) and any(
                base.__name__ == "BaseModel" for base in cls.__mro__[1:]):
            try:
                schema = dict(method())
            except Exception:  # noqa: BLE001 - foreign model, best effort
                return {"type": "object"}
            defs = schema.pop("$defs", None) or schema.pop("definitions", None)
            if isinstance(defs, dict):
                for def_name, def_schema in defs.items():
                    components.setdefault(def_name, def_schema)
            schema.pop("title", None)
            return schema
    # msgspec Struct.
    if any(base.__name__ == "Struct" for base in cls.__mro__[1:]):
        try:
            import msgspec

            schema = msgspec.json.schema(cls)
            defs = schema.pop("$defs", {})
            for def_name, def_schema in defs.items():
                components.setdefault(def_name, def_schema)
            if "$ref" in schema:
                ref_name = schema["$ref"].rsplit("/", 1)[-1]
                return components.pop(ref_name, {"type": "object"})
            return schema
        except Exception:  # noqa: BLE001 - best effort
            return {"type": "object"}
    if dataclasses.is_dataclass(cls):
        try:
            hints = typing.get_type_hints(cls)
        except Exception:  # noqa: BLE001
            hints = {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in dataclasses.fields(cls):
            properties[field.name] = schema_for(
                hints.get(field.name, field.type), components)
            if field.default is dataclasses.MISSING and \
                    field.default_factory is dataclasses.MISSING:  # type: ignore[comparison-overlap]
                required.append(field.name)
        schema = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        return schema
    if hasattr(cls, "__annotations__") and hasattr(cls, "__total__"):
        # TypedDict.
        try:
            hints = typing.get_type_hints(cls)
        except Exception:  # noqa: BLE001
            hints = dict(cls.__annotations__)
        properties = {name: schema_for(hint, components)
                      for name, hint in hints.items()}
        schema = {"type": "object", "properties": properties}
        required_keys = getattr(cls, "__required_keys__", None)
        if required_keys:
            schema["required"] = sorted(required_keys)
        return schema
    return None


def _is_model_type(annotation: Any) -> bool:
    return isinstance(annotation, type) and (
        dataclasses.is_dataclass(annotation)
        or hasattr(annotation, "__total__")
        or any(base.__name__ in ("BaseModel", "Struct")
               for base in annotation.__mro__[1:]))


def _operation_id(method: str, path: str, handler: Any,
                  seen: set[str]) -> str:
    base = getattr(handler, "__name__", "") or "static"
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", f"{method}_{path}_{base}").strip("_")
    candidate, counter = slug, 2
    while candidate in seen:
        candidate = f"{slug}_{counter}"
        counter += 1
    seen.add(candidate)
    return candidate


def generate_openapi(app: Any) -> dict[str, Any]:
    """OpenAPI 3.1 document for an App's current route table."""
    problem = getattr(app, "problem_details", True)
    if problem:
        components: dict[str, Any] = {
            "Problem": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "integer"},
                    "detail": {"type": "string"},
                    "instance": {"type": "string"},
                    "error": {"type": "string"},
                    "errors": {"type": "array", "items": {
                        "type": "object",
                        "properties": {
                            "loc": {"type": "array",
                                    "items": {"type": "string"}},
                            "msg": {"type": "string"},
                            "type": {"type": "string"},
                        },
                    }},
                },
                "required": ["type", "title", "status"],
            }
        }
        error_content = {"application/problem+json": {
            "schema": {"$ref": "#/components/schemas/Problem"}}}
    else:
        components = {
            "Error": {
                "type": "object",
                "properties": {"error": {"type": "string"}},
                "required": ["error"],
            }
        }
        error_content = {"application/json": {
            "schema": {"$ref": "#/components/schemas/Error"}}}
    paths: dict[str, Any] = {}
    seen_ids: set[str] = set()
    prefix = getattr(app, "prefix", "") or ""
    skip_paths = {prefix + path for path in
                  (app.openapi_path, app.docs_path, app.redoc_path) if path}
    for route in app.router.routes:
        if route.websocket or route.path in skip_paths:
            continue
        if route.name in ("__cors_options__", "__prefix_root_alias__"):
            continue  # framework plumbing, not API surface
        handler = route.handler
        plan = route.call_plan or ()
        by_name = {param.name: param for param in plan}
        # Resolve string annotations (future-annotations) via the
        # handler's module globals where the call plan could not.
        hints: dict[str, Any] = {}
        if handler is not None:
            try:
                hints = typing.get_type_hints(handler)
            except Exception:  # noqa: BLE001
                hints = {}

        def annotation_of(param: Any) -> Any:
            annotation = hints.get(param.name, param.annotation)
            return annotation
        parameters: list[dict[str, Any]] = []
        for name in route.params:
            param = by_name.get(name)
            annotation = annotation_of(param) if param else str
            parameters.append({
                "name": name, "in": "path", "required": True,
                "schema": schema_for(annotation, components) or {"type": "string"},
            })
        request_body: dict[str, Any] | None = None
        has_validation = False
        for param in plan:
            if param.param_marker is not None:
                marker = param.param_marker
                annotation = annotation_of(param)
                schema = schema_for(annotation, components) \
                    or {"type": "string"}
                marker_entry: dict[str, Any] = {
                    "name": marker.wire_name(param.name),
                    "in": marker.source,
                    "required": marker.required
                    and not _allows_none(annotation)
                    and (param.default is inspect.Parameter.empty
                         or param.default is marker),
                    "schema": schema,
                }
                if not marker.required and isinstance(
                        marker.default, (str, int, float, bool)):
                    marker_entry["schema"] = {**schema, "default": marker.default}
                if marker.description:
                    marker_entry["description"] = marker.description
                parameters.append(marker_entry)
                has_validation = True
                continue
            if param.name in route.params or param.is_request \
                    or param.marker is not None:
                continue
            annotation = annotation_of(param)
            if isinstance(annotation, type) and app.providers.knows(annotation):
                continue
            if _is_model_type(annotation) or param.name in _BODY_NAMES:
                has_validation = True
                schema = schema_for(annotation, components) \
                    or {"type": "object"}
                request_body = {
                    "required": param.default is inspect.Parameter.empty,
                    "content": {"application/json": {"schema": schema}},
                }
                continue
            schema = schema_for(annotation, components)
            entry: dict[str, Any] = {
                "name": param.name, "in": "query",
                "required": param.default is inspect.Parameter.empty,
                "schema": schema or {"type": "string"},
            }
            if param.default is not inspect.Parameter.empty \
                    and isinstance(param.default, (str, int, float, bool)):
                entry["schema"] = {**entry["schema"], "default": param.default}
            parameters.append(entry)
        if route.allowed_types or route.max_size is not None:
            request_body = {
                "required": True,
                "content": {"multipart/form-data": {"schema": {
                    "type": "object",
                    "properties": {"file": {"type": "string",
                                            "format": "binary"}},
                }}},
            }

        doc = inspect.getdoc(handler) if handler else None
        summary = getattr(route, "summary", None) or (
            doc.splitlines()[0] if doc else None) or (
            getattr(handler, "__name__", "static route").replace("_", " "))
        tags = getattr(route, "tags", None) or [
            route.path.strip("/").split("/")[0] or "root"]
        status = str(getattr(route, "status_code", None) or 200)
        if getattr(route, "sse", False):
            responses: dict[str, Any] = {status: {
                "description": "Server-sent events stream",
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            }}
        else:
            return_annotation = inspect.Parameter.empty
            if handler is not None:
                try:
                    return_annotation = typing.get_type_hints(handler).get(
                        "return", inspect.Parameter.empty)
                except Exception:  # noqa: BLE001
                    return_annotation = getattr(
                        handler, "__annotations__", {}).get(
                            "return", inspect.Parameter.empty)
            response_schema = schema_for(return_annotation, components)
            responses = {status: {
                "description": "Successful response",
                "content": {"application/json": {
                    "schema": response_schema or {"type": "object"}}},
            }}
        if has_validation:
            responses["422"] = {
                "description": "Validation Error",
                "content": error_content,
            }
        responses["default"] = {
            "description": "Error",
            "content": error_content,
        }
        operation: dict[str, Any] = {
            "operationId": _operation_id(route.method, route.path,
                                         handler, seen_ids),
            "summary": summary,
            "tags": list(tags),
            "responses": responses,
        }
        if doc and len(doc.splitlines()) > 1:
            operation["description"] = doc
        if parameters:
            operation["parameters"] = parameters
        if request_body is not None:
            operation["requestBody"] = request_body
        route_security = _security_requirement(
            getattr(route, "security", None))
        if route_security:
            operation["security"] = route_security
        # Schema paths stay relative to the mount; servers carries
        # the prefix (see App(prefix=...)).
        schema_path = route.path
        if prefix and schema_path.startswith(prefix):
            schema_path = schema_path[len(prefix):] or "/"
        paths.setdefault(schema_path, {})[route.method.lower()] = operation

    info: dict[str, Any] = {"title": app.title, "version": app.version}
    if app.description:
        info["description"] = app.description
    document: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": info,
        "paths": paths,
        "components": {"schemas": components},
    }
    schemes = getattr(app, "_security_schemes", {})
    if schemes:
        document["components"]["securitySchemes"] = {
            name: scheme.to_openapi() for name, scheme in schemes.items()}
    global_security = _security_requirement(
        getattr(app, "_global_security", None))
    if global_security:
        document["security"] = global_security
    if prefix:
        document["servers"] = [{"url": prefix}]
    return document


def _allows_none(annotation: Any) -> bool:
    return type(None) in typing.get_args(annotation)


def _security_requirement(spec: Any) -> list[dict[str, list[str]]]:
    from .security import normalize_security

    return [{name: scopes} for name, scopes in normalize_security(spec)]


def swagger_html(openapi_path: str, title: str) -> str:
    """Swagger UI page. Assets load from CDN (no vendored JS); offline,
    the page degrades to a note plus the raw schema link."""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>{title} — API docs</title>
<link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head><body>
<div id="swagger-ui"></div>
<noscript><p>Swagger UI needs JavaScript and network access to the CDN.
The raw schema is at <a href="{openapi_path}">{openapi_path}</a>.</p></noscript>
<p id="offline" hidden>Could not load Swagger UI assets from the CDN
(offline?). The raw OpenAPI schema is at
<a href="{openapi_path}">{openapi_path}</a>.</p>
<script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"
        onerror="document.getElementById('offline').hidden=false"></script>
<script>
if (window.SwaggerUIBundle) {{
  SwaggerUIBundle({{url: "{openapi_path}", dom_id: "#swagger-ui",
    persistAuthorization: true}});
}} else {{
  document.getElementById('offline').hidden = false;
}}
</script></body></html>"""


def redoc_html(openapi_path: str, title: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>{title} — API docs</title></head><body>
<redoc spec-url="{openapi_path}"></redoc>
<p id="offline" hidden>Could not load ReDoc assets from the CDN
(offline?). The raw OpenAPI schema is at
<a href="{openapi_path}">{openapi_path}</a>.</p>
<script src="https://cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js"
        onerror="document.getElementById('offline').hidden=false"></script>
</body></html>"""
