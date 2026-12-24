# Routes and handlers

A route connects a URL and HTTP method to a Python function.
You write the function; Darter reads its parameters, calls it, and turns its return value into a response.

!!! tip "What this means"
    Annotate parameters with types — including payload/response **classes**
    (dataclass / TypedDict / pydantic / msgspec `Struct`) — and Darter
    validates, documents (OpenAPI) and serializes for you. Raw `request`
    is an advanced escape hatch, not the default.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Add an endpoint? | `@app.get("/path")` (or post/put/patch/delete) on a function |
| Get a value from the URL path? | `{user_id}` in the path + `user_id: int` parameter |
| Get a query value (`?limit=3`)? | A parameter with a default: `limit: int = 10` |
| Take a typed payload? | `payload: CreateUser` where `CreateUser` is a dataclass/TypedDict/pydantic/msgspec class — validated, 422 on bad input, handler never runs |
| Return a typed response? | Annotate `-> UserOut` and return `UserOut(...)` — serialized to JSON, documented in OpenAPI |
| Read headers/cookies? | Typed injection: `darter.Header()` / `darter.Cookie()` / `darter.Query(alias=...)` |
| Catch the rest of a path? | Final segment `{file_path:path}` — captures slashes too, may be empty |
| Return JSON / text / a status code? | Return a response class / `dict` / `str` / `(201, {...})` tuple |
| Raw request access? | Advanced: take `request` — see [Advanced: the raw request](#advanced-the-raw-request) |
| Return an error? | `raise darter.NotFound("...")` (or the matching exception) — see [Middleware & errors](middleware-errors.md) |
| Build a URL for a named route? | `app.router.url_for("user", user_id=42)` (there is no `app.url_for`) |
| Group routes like FastAPI's `APIRouter`? | Not built in: register from helper functions that take `app`, or mount everything under `App(prefix="/api")` |

## Basic example — typed payload and response classes

```python
from dataclasses import dataclass

import darter

app = darter.App()


@dataclass
class CreateUser:          # payload class
    name: str
    age: int


@dataclass
class UserOut:             # response class
    id: int
    name: str


@app.post("/users")
async def create_user(payload: CreateUser) -> UserOut:
    return UserOut(id=1, name=payload.name)
# POST /users {"name":"Ada","age":36} -> {"id":1,"name":"Ada"}
# POST /users {"name":"Ada"}          -> 422, handler never runs


@app.get("/users/{user_id}/items")
async def items(user_id: int, limit: int = 10, q: str = "") -> dict:
    return {"user_id": user_id, "limit": limit, "q": q}
# GET /users/42/items?limit=3&q=hi ; /users/abc/items -> 400

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
```

Payload/response classes can be `dataclass`, `TypedDict`, pydantic models,
or msgspec `Struct` (fastest — native decode). The class is the schema:
validation, OpenAPI `requestBody`/response documentation, and JSON
serialization all come from the type hint. This is FastAPI's
`response_model` ergonomics without the extra argument.

Parameters are filled in automatically:

- **Payload class** — a parameter annotated with a model class receives
  the validated JSON body.
- **Path parameters** — `user_id` matches `{user_id}` in the path.
- **Query parameters** — `limit` and `q` come from `?limit=3&q=hi`; the default is used when absent.
- **Headers/cookies** — typed injection with `darter.Header()` /
  `darter.Cookie()`. See [Depends & validation](depends-validation.md).

## Methods and route options

| Decorator | Matches |
|---|---|
| `@app.get/post/put/patch/delete/head/options(path, **opts)` | That one method |
| `@app.route(path, methods=("GET", "POST"), **opts)` | Every method listed, including custom ones |

```python
@app.route("/thing", methods=("GET", "POST", "PURGE"), name="thing")
async def thing(request): ...          # sync def handlers also allowed
@app.get("/users/{user_id}", name="user")
async def get_user(user_id: int): ...
url = app.router.url_for("user", user_id=42)   # "/users/42"
```

| Option | Default | Meaning |
|---|---|---|
| `name` | `None` | Name for `app.router.url_for(name, **params)` |
| `max_size` | `None` | Per-route upload cap, e.g. `"10MB"` (see Uploads) |
| `types` | `None` | Allowed upload types, e.g. `["image/*", ".pdf"]` |
| `stream_body` | `False` | Stream the body instead of buffering it |
| `tags` / `summary` | `None` | OpenAPI grouping / one-line summary (see [OpenAPI](openapi.md)) |
| `status_code` | `None` | Documented status in OpenAPI only — wire status comes from your return, e.g. `return 201, {...}` |
| `security` | `None` | OpenAPI security requirement for this route (see [Battle-ready](battle-ready.md)) |
| `timeout` | `None` | Per-route handler timeout, seconds → 504 |
| `max_body` | `None` | Per-route body cap, e.g. `"1MB"` → 413 |

Paths are literals, whole-segment `{name}` captures, or a final
catch-all `{name:path}` capturing the remaining path (slashes included,
possibly empty) — literal and single-segment routes beat a catch-all:

```python
@app.get("/files/{file_path:path}")
async def serve(file_path: str):
    return {"path": file_path}   # GET /files/a/b.txt -> {"path": "a/b.txt"}
```

Unknown options raise `TypeError` at decoration time, so typos fail loudly at startup.

## What you can return

| Return | Response |
|---|---|
| Response class instance (dataclass/msgspec/pydantic) | JSON, `200` |
| `dict` / `list` | JSON, `200` |
| `str` | `text/plain`, `200` |
| `bytes` / `bytearray` | `application/octet-stream`, `200` |
| `None` | `204`, empty |
| `(status, payload)` | Payload coerced as above, status overridden |
| `darter.Response` | Sent as-is |
| Async generator | Streamed as `text/event-stream` (see SSE) |

For full control (status, cookies, headers), build a `Response` yourself
— see Advanced below. `Response` offers `.json()`, `.text()`, `.html()`,
`.redirect()`, `.stream()` and `.empty()` classmethods.

## Advanced: the raw request

Take a parameter named `request` (or annotated `Request`) only when typed
parameters aren't enough: raw headers/cookies, unvalidated bodies,
streaming, middleware state. `Response` classmethods include
`.redirect(url, status=302)` and `.empty()` (204), plus
`resp.set_cookie(...)` / `resp.delete_cookie(...)` (path/domain must match
the original cookie to delete it).

| Access | Gives you |
|---|---|
| `request.method`, `request.path`, `request.path_params` | Method, decoded path, raw path captures |
| `request.query` | `dict[str, str]`, last value wins, blanks kept |
| `request.header(name)`, `request.headers`, `request.cookies` | Headers (case-insensitive) and cookies |
| `request.body` | Buffered body `bytes` — a property, **not** awaitable |
| `await request.json()` / `.text()` / `.form()` | Parsed body (`form()` is urlencoded only) |
| `request.state` | Free-form dict for your middleware to stash data |

```python
@app.post("/echo")
async def echo(request):
    data = await request.json()
    resp = darter.Response.json({"got": data}, status=201)
    resp.set_cookie("session", "abc123", max_age=60, same_site="Lax")
    return resp
```

Parameter conversion supports `int`, `float`, `bool` (`true/1/yes/on/false/0/no/off`) and `str`, including `Optional[X]`. Any other annotation receives the raw string. A required parameter with no path/query/default match replies `422` (problem details, `loc: ["query", "x"]`); a value that fails type conversion (`?q=abc` for `int`) replies `400`. Missing/bad `Header()`/`Cookie()`/`Query()` markers are `422`.

## Advanced / internals

- Paths are literals, whole-segment `{name}` captures, or a final `{name:path}` catch-all. A literal route beats a parameter route, which beats a catch-all, and the trie backtracks, so `/a/b/c` and `/a/{x}/d` coexist correctly.
- `HEAD` falls back to the `GET` handler with the body suppressed; an explicit `@app.head` wins. Unregistered `OPTIONS` on a known path auto-replies `200` with an `Allow` header.
- Unknown path → `404`; known path, wrong method → `405` with `Allow`. These are produced before dispatch, so middleware does not run for them.
- Parameter resolution order is cached per handler: `BackgroundTasks` → `Header()`/`Cookie()`/`Query()` marker → path → `Request` → `Depends`/`DI(...)` marker → body model → provider-by-type → query → default.
- Decorators return your function unchanged, so handlers stay plain, testable Python functions and can be stacked.

## Common mistakes

- **Expecting `{id:int}` converters.** They do not exist; conversion comes from the parameter annotation. (Catch-alls do exist: final segment `{name:path}`.)
- **`methods="GET"`** — a bare string iterates character by character. Always pass a tuple: `methods=("GET",)`.
- **`app.url_for(...)`** — there is no such method; use `app.router.url_for(...)`.
- **Writing your own CORS middleware.** CORS is built in: `app.add_cors(origins=[...])` (Phase 4) — see [Battle-ready](battle-ready.md#cors).
- **Bad JSON is a `500`, not a `400`.** `request.json()` raises `json.JSONDecodeError`, which is not mapped. Catch it if clients may send invalid JSON.
- **Multi-value query params** (`?tag=a&tag=b`) collapse to the last value; there is no list form.
