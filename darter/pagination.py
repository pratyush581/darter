"""Signed cursor (keyset) pagination for lists and SQLite queries.

Why cursors instead of ``OFFSET``?  Offset pages drift when rows are
inserted or deleted between requests (you see a row twice, or never),
and the database still scans every skipped row.  A cursor remembers
*where* the last page ended — the sort-key value of its last row — so
the next page is "rows after this key", which is stable under inserts
and uses an index instead of a scan.

The one requirement: **a stable, unique total order**.  Sort by a
column (or tuple of columns) that never ties — ``(created_at, id)``,
not ``created_at`` alone — and always sort the same way.  :func:`page`
checks list input for duplicate keys; for SQL, make the last key
column a primary/unique key.

Cursors are opaque and tamper-evident: the key values are JSON inside
base64url, signed with HMAC-SHA256.  Clients can pass a cursor back
but cannot forge one (e.g. to jump into another tenant's key range —
though you must still scope the query itself per tenant; a cursor is
not an authorization token).

Beginner shape::

    from darter.pagination import CursorCodec, page

    codec = CursorCodec(secret="change-me")          # from config/env
    users = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    first = page(users, limit=1, key="id", codec=codec)
    second = page(users, cursor=first.next_cursor, limit=1,
                  key="id", codec=codec)
    # first.items == [{"id": 1, ...}], second.items == [{"id": 2, ...}]
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CursorCodec",
    "InvalidCursor",
    "Page",
    "clamp_limit",
    "openapi_params",
    "page",
    "paginate_list",
    "sqlite_page",
]

_DEFAULT_LIMIT = 20
_MAX_LIMIT = 100
_MAX_CURSOR_BYTES = 4096
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCALARS = (str, int, float, bool, type(None))


class InvalidCursor(ValueError):
    """Cursor is malformed, forged, expired, or for another ordering."""


def clamp_limit(limit: Any = None, *, default: int = _DEFAULT_LIMIT,
                maximum: int = _MAX_LIMIT) -> int:
    """Bound a client-supplied ``limit`` to ``[1, maximum]``.

    ``None`` means ``default``.  Out-of-range values are clamped, not
    rejected, so ``?limit=100000`` quietly becomes one max-size page
    instead of a memory incident.  Non-numeric input raises
    ``ValueError`` (map it to a 400/422 in your handler).
    """
    if maximum < 1 or default < 1:
        raise ValueError("default and maximum must be >= 1")
    if limit is None:
        return min(default, maximum)
    if isinstance(limit, bool):
        raise ValueError("limit must be an integer")
    try:
        value = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit must be an integer, got {limit!r}") from exc
    return max(1, min(value, maximum))


class CursorCodec:
    """Encode/decode signed opaque cursors.

    ``secret``: bytes or str, at least 16 characters — use a random
    config/env secret, never a literal in real code.  ``max_age``
    (seconds, optional) makes cursors expire; ``None`` = no expiry.
    Rotating the secret invalidates outstanding cursors (clients just
    restart from page one — handle :class:`InvalidCursor` as a 400).
    """

    def __init__(self, secret: bytes | str, *, max_age: float | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        raw = secret.encode() if isinstance(secret, str) else bytes(secret)
        if len(raw) < 16:
            raise ValueError("cursor secret must be at least 16 bytes")
        self._secret = raw
        self._max_age = max_age
        self._clock = clock

    def encode(self, key: Sequence[Any], *, direction: str = "next") -> str:
        if direction not in ("next", "prev"):
            raise ValueError("direction must be 'next' or 'prev'")
        payload: dict[str, Any] = {"v": 1, "k": list(key), "d": direction}
        if self._max_age is not None:
            payload["exp"] = self._clock() + self._max_age
        body = _b64(json.dumps(payload, separators=(",", ":"),
                               ensure_ascii=False).encode())
        return f"{body}.{_b64(self._sign(body))}"

    def decode(self, cursor: str) -> tuple[list[Any], str]:
        """Return ``(key_values, direction)`` or raise InvalidCursor."""
        if not isinstance(cursor, str) or len(cursor) > _MAX_CURSOR_BYTES:
            raise InvalidCursor("cursor is missing or too large")
        try:
            body, sig = cursor.split(".", 1)
            given = _unb64(sig)
        except Exception as exc:
            raise InvalidCursor("malformed cursor") from exc
        if not hmac.compare_digest(given, self._sign(body)):
            raise InvalidCursor("cursor signature mismatch")
        try:
            payload = json.loads(_unb64(body))
        except Exception as exc:
            raise InvalidCursor("malformed cursor payload") from exc
        if (not isinstance(payload, dict) or payload.get("v") != 1
                or not isinstance(payload.get("k"), list)
                or payload.get("d") not in ("next", "prev")
                or not all(isinstance(v, _SCALARS) for v in payload["k"])):
            raise InvalidCursor("unsupported cursor payload")
        exp = payload.get("exp")
        if exp is not None and not isinstance(exp, (int, float)):
            raise InvalidCursor("unsupported cursor payload")
        if exp is not None and self._clock() > float(exp):
            raise InvalidCursor("cursor expired; restart from the first page")
        return payload["k"], payload["d"]

    def _sign(self, body: str) -> bytes:
        return hmac.new(self._secret, body.encode(), hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Page:
    """One page plus the cursors to its neighbours."""

    items: list[Any]
    limit: int
    next_cursor: str | None = None
    prev_cursor: str | None = None
    has_next: bool = False
    has_prev: bool = False

    def to_dict(self, *, item: Callable[[Any], Any] | None = None) -> dict[str, Any]:
        """JSON-ready shape: ``{items, limit, next_cursor, prev_cursor,
        has_next, has_prev}``.  ``item`` maps each row if needed."""
        return {
            "items": [item(i) if item else i for i in self.items],
            "limit": self.limit,
            "next_cursor": self.next_cursor,
            "prev_cursor": self.prev_cursor,
            "has_next": self.has_next,
            "has_prev": self.has_prev,
        }


def _key_of(item: Any, key: Any) -> tuple[Any, ...]:
    if key is None:
        value = item
    elif isinstance(key, str):
        value = item[key] if isinstance(item, dict) else getattr(item, key)
    elif isinstance(key, (list, tuple)):
        return tuple(_key_of(item, part)[0] for part in key)
    else:
        value = key(item)
    values = value if isinstance(value, tuple) else (value,)
    if not all(isinstance(v, _SCALARS) for v in values):
        raise ValueError(
            "cursor key values must be str/int/float/bool/None, "
            f"got {values!r}; convert dates/UUIDs to str or epoch first")
    return values


def _codec(codec: CursorCodec | None, secret: Any) -> CursorCodec:
    if codec is not None:
        return codec
    if secret is not None:
        return CursorCodec(secret)
    raise ValueError("pass codec=CursorCodec(secret) or secret=...; "
                     "unsigned cursors are forgeable, so there is no default")


def page(items: Iterable[Any], *, cursor: str | None = None,
         limit: Any = None, key: Any = None,
         codec: CursorCodec | None = None, secret: Any = None,
         default_limit: int = _DEFAULT_LIMIT,
         max_limit: int = _MAX_LIMIT) -> Page:
    """Paginate an already-sorted sequence by keyset cursor.

    ``items`` must be sorted ascending by ``key`` (a field name, a
    tuple of field names, a callable returning a scalar/tuple, or
    ``None`` if the items themselves are the keys) with **unique**
    keys — duplicates raise ``ValueError`` because a cursor cannot
    tell tied rows apart.  Sorting is your job (it usually happened
    in SQL); this checks the order is non-decreasing as it scans.
    """
    rows = list(items)
    keys = [_key_of(row, key) for row in rows]
    for prev, cur in zip(keys, keys[1:], strict=False):
        if cur < prev:
            raise ValueError("items are not sorted ascending by key")
        if cur == prev:
            raise ValueError(
                f"duplicate pagination key {cur!r}: add a unique "
                "tiebreaker (e.g. key=('created_at', 'id'))")
    size = clamp_limit(limit, default=default_limit, maximum=max_limit)
    codec = _codec(codec, secret)
    start, end = 0, min(size, len(rows))
    anchor: tuple | None = None
    if cursor is not None:
        values, direction = codec.decode(cursor)
        anchor = tuple(values)
        if direction == "next":
            start = _bisect_right(keys, anchor)
            end = min(start + size, len(rows))
        else:
            end = _bisect_left(keys, anchor)
            start = max(0, end - size)
    return _make_page(rows[start:end], keys[start:end], size, codec,
                      has_prev=start > 0, has_next=end < len(rows),
                      anchor=anchor)


paginate_list = page


def _bisect_left(keys: list[tuple], anchor: tuple) -> int:
    lo, hi = 0, len(keys)
    while lo < hi:
        mid = (lo + hi) // 2
        if keys[mid] < anchor:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _bisect_right(keys: list[tuple], anchor: tuple) -> int:
    lo, hi = 0, len(keys)
    while lo < hi:
        mid = (lo + hi) // 2
        if keys[mid] <= anchor:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _make_page(rows: list, keys: list[tuple], size: int,
               codec: CursorCodec, *, has_prev: bool,
               has_next: bool, anchor: tuple | None = None) -> Page:
    # Empty page (rows deleted since the cursor was issued): hand back
    # a prev cursor anchored where the client came from, not a dead end.
    prev_key = keys[0] if keys else anchor
    next_key = keys[-1] if keys else anchor
    return Page(
        items=rows, limit=size,
        next_cursor=codec.encode(next_key, direction="next")
        if has_next and next_key is not None else None,
        prev_cursor=codec.encode(prev_key, direction="prev")
        if has_prev and prev_key is not None else None,
        has_next=has_next, has_prev=has_prev)


def sqlite_page(conn: sqlite3.Connection, *, table: str,
                order_by: Sequence[str | tuple[str, str]],
                columns: Sequence[str] = ("*",), cursor: str | None = None,
                limit: Any = None, where: str | None = None,
                params: Sequence[Any] = (),
                codec: CursorCodec | None = None, secret: Any = None,
                default_limit: int = _DEFAULT_LIMIT,
                max_limit: int = _MAX_LIMIT) -> Page:
    """Keyset-paginate a SQLite table; rows come back as dicts.

    ``order_by`` is the stable unique ordering, e.g.
    ``["created_at", "id"]`` or ``[("created_at", "desc"), "id"]`` —
    end it with a unique column.  ``table``/``columns``/``order_by``
    are validated identifiers; ``where`` is a developer-written SQL
    fragment (never interpolate user input into it) with values bound
    via ``params``.  The keyset predicate is generated, so page N
    costs the same as page 1 given an index on the ordering columns.
    """
    _ident(table, "table")
    cols = list(columns) or ["*"]
    for col in cols:
        if col != "*":
            _ident(col, "column")
    ordering: list[tuple[str, bool]] = []  # (column, descending)
    for entry in order_by:
        if isinstance(entry, tuple):
            name, direction = entry
            if direction.lower() not in ("asc", "desc"):
                raise ValueError(f"bad sort direction {direction!r}")
            ordering.append((_ident(name, "order_by"), direction.lower() == "desc"))
        else:
            ordering.append((_ident(entry, "order_by"), False))
    if not ordering:
        raise ValueError("order_by needs at least one (unique) column")
    size = clamp_limit(limit, default=default_limit, maximum=max_limit)
    codec = _codec(codec, secret)

    direction = "next"
    anchor: list[Any] | None = None
    if cursor is not None:
        anchor, direction = codec.decode(cursor)
        if len(anchor) != len(ordering):
            raise InvalidCursor(
                "cursor was issued for a different ordering; restart paging")

    clauses: list[str] = []
    args: list[Any] = list(params)
    if where:
        clauses.append(f"({where})")
    if anchor is not None:
        predicate, pred_args = _keyset_predicate(ordering, anchor,
                                                 forward=direction == "next")
        clauses.append(predicate)
        args.extend(pred_args)
    # For "prev" we scan backwards from the anchor, then flip the rows.
    flip = direction == "prev"
    order_sql = ", ".join(
        f'"{name}" {"DESC" if desc != flip else "ASC"}'
        for name, desc in ordering)
    # Always select ordering columns so cursors can be built even when
    # the caller asked for a narrower column list.
    select_cols = list(dict.fromkeys(
        cols + [name for name, _ in ordering])) if "*" not in cols else cols
    sql = (f'SELECT {", ".join(select_cols)} FROM "{table}"'
           + (f" WHERE {' AND '.join(clauses)}" if clauses else "")
           + f" ORDER BY {order_sql} LIMIT ?")
    args.append(size + 1)  # one extra row tells us if another page exists
    cur = conn.execute(sql, args)
    names = [d[0] for d in cur.description]
    fetched = [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
    extra = len(fetched) > size
    rows = fetched[:size]
    if flip:
        rows.reverse()
    keys = [tuple(row[name] for name, _ in ordering) for row in rows]
    if "*" not in cols:
        rows = [{c: row[c] for c in cols} for row in rows]
    if direction == "next":
        has_next, has_prev = extra, cursor is not None
    else:
        has_prev, has_next = extra, cursor is not None
    return _make_page(rows, keys, size, codec,
                      has_prev=has_prev, has_next=has_next,
                      anchor=tuple(anchor) if anchor is not None else None)


def _keyset_predicate(ordering: list[tuple[str, bool]], anchor: list[Any],
                      *, forward: bool) -> tuple[str, list[Any]]:
    """``(a > ?) OR (a = ? AND b > ?)`` with per-column direction."""
    terms, args = [], []
    for i, (name, desc) in enumerate(ordering):
        # "After" in sort order: > for ASC, < for DESC; prev flips both.
        after = ">" if desc != forward else "<"
        equals = [f'"{ordering[j][0]}" = ?' for j in range(i)]
        terms.append("(" + " AND ".join([*equals, f'"{name}" {after} ?']) + ")")
        args.extend(anchor[:i + 1])
    return "(" + " OR ".join(terms) + ")", args


def _ident(name: Any, what: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ValueError(f"invalid {what} identifier {name!r}")
    return name


def openapi_params(*, default_limit: int = _DEFAULT_LIMIT,
                   max_limit: int = _MAX_LIMIT) -> list[dict[str, Any]]:
    """OpenAPI 3.1 query-parameter dicts for ``limit`` + ``cursor``.

    Merge into an operation's ``parameters`` list so the generated
    docs show the same bounds :func:`clamp_limit` enforces.
    """
    return [
        {"name": "limit", "in": "query", "required": False,
         "description": "Page size (clamped to the maximum).",
         "schema": {"type": "integer", "minimum": 1,
                    "maximum": max_limit, "default": default_limit}},
        {"name": "cursor", "in": "query", "required": False,
         "description": "Opaque cursor from a previous page's "
                        "next_cursor/prev_cursor. Omit for page one.",
         "schema": {"type": "string"}},
    ]
