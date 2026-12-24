# Routes and handlers

A route connects a URL and HTTP method to a Python function.
You write the function; Darter reads its parameters, calls it, and turns its return value into a response.

!!! tip "What this means"
    No classes, no registration boilerplate, no response objects required. Annotate a parameter `int` and Darter converts the text from the URL for you — or replies `400` if it cannot.

## How do I…? (the short answers)

| Question | Answer |
|---|---|
| Add an endpoint? | `@app.get("/path")` (or post/put/patch/delete) on a function |
| Get a value from the URL path? | `{user_id}` in the path + `user_id: int` parameter |
| Get a query value (`?limit=3`)? | A parameter with a default: `limit: int = 10` |
| Read headers/cookies/body? | Typed injection: `darter.Header()` / `darter.Cookie()` / `darter.Query(alias=...)`. Or take `request`: `request.header(...)`, `request.cookies`, `await request.json()` |
| Catch the rest of a path? | Final segment `{file_path:path}` — captures slashes too, may be empty |
| Validate a JSON body? | Annotate a parameter with a dataclass/TypedDict/pydantic/msgspec model — 422 on bad input, handler never runs |
| Return JSON / text / a status code? | Return a `dict` / `str` / `(201, {...})` tuple |
| Return an error? | `raise darter.NotFound("...")` (or the matching exception) — see [Middleware & errors](middleware-errors.md) |
| Build a URL for a named route? | `app.router.url_for("user", user_id=42)` (there is no `app.url_for`) |
| Group routes like FastAPI's `APIRouter`? | Not built in: register from helper functions that take `app`, or mount everything under `App(prefix="/api")` |

## Basic example

```python
import darter

app = darter.App()

@app.get("/users/{user_id}/items")
async def items(request, user_id: int, limit: int = 10, q: str = ""):
    return {"user_id": user_id, "limit": limit, "q": q,
            "auth": request.header("authorization"),
            "session": request.cookies.get("session")}
# GET /users/42/items?limit=3&q=hi ; /users/abc/items -> 400

if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
```

Three kinds of parameter are filled in automatically:

- **Path parameters** — `user_id` matches `{user_id}` in the path.
- **Query parameters** — `limit` and `q` come from `?limit=3&q=hi`; the default is used when absent.
- **The request** — a parameter named `request`, or annotated `Request`, receives the whole request object.

Headers and cookies can also be injected as typed parameters with
`darter.Header()` / `darter.Cookie()` (Phase 4), and a JSON body as a
validated model parameter — see
[Depends & validation](depends-validation.md). Reading them off `request`
always works.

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
| `dict` / `list` | JSON, `200` |
| `str` | `text/plain`, `200` |
| `bytes` / `bytearray` | `application/octet-stream`, `200` |
| `None` | `204`, empty |
| `(status, payload)` | Payload coerced as above, status overridden |
| `darter.Response` | Sent as-is |
| Async generator | Streamed as `text/event-stream` (see SSE) |

For full control, build a `Response` yourself:

```python
@app.post("/echo")
async def echo(request):
    data = await request.json()
    resp = darter.Response.json({"got": data}, status=201)
    resp.set_cookie("session", "abc123", max_age=60, same_site="Lax")
    return resp
```

`Response` also offers `.text()`, `.html()`, `.redirect(url, status=302)`,
`.stream(async_gen)` and `.empty()` (204) classmethods, plus
`resp.set_cookie(...)` / `resp.delete_cookie(...)` (path/domain must match
the original cookie to delete it).

## Reading the request

| Access | Gives you |
|---|---|
| `request.method`, `request.path`, `request.path_params` | Method, decoded path, raw path captures |
| `request.query` | `dict[str, str]`, last value wins, blanks kept |
| `request.header(name)`, `request.headers`, `request.cookies` | Headers (case-insensitive) and cookies |
| `request.body` | Buffered body `bytes` — a property, **not** awaitable |
| `await request.json()` / `.text()` / `.form()` | Parsed body (`form()` is urlencoded only) |
| `request.state` | Free-form dict for your middleware to stash data |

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
