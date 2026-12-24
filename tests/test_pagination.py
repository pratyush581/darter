import sqlite3

import pytest

from darter.pagination import (
    CursorCodec,
    InvalidCursor,
    clamp_limit,
    openapi_params,
    page,
    sqlite_page,
)

SECRET = "test-secret-at-least-16-chars"


def codec(**kw):
    return CursorCodec(SECRET, **kw)


def rows(n=10):
    return [{"id": i, "name": f"u{i}"} for i in range(1, n + 1)]


def test_clamp_limit_bounds():
    assert clamp_limit(None) == 20
    assert clamp_limit(0) == 1
    assert clamp_limit(-5) == 1
    assert clamp_limit(10_000) == 100
    assert clamp_limit("7") == 7
    assert clamp_limit(None, default=5, maximum=3) == 3
    with pytest.raises(ValueError):
        clamp_limit("lots")
    with pytest.raises(ValueError):
        clamp_limit(True)


def test_list_pages_walk_forward_and_back():
    data = rows()
    first = page(data, limit=3, key="id", codec=codec())
    assert [r["id"] for r in first.items] == [1, 2, 3]
    assert first.has_next and not first.has_prev
    assert first.prev_cursor is None

    second = page(data, cursor=first.next_cursor, limit=3,
                  key="id", codec=codec())
    assert [r["id"] for r in second.items] == [4, 5, 6]
    assert second.has_next and second.has_prev

    back = page(data, cursor=second.prev_cursor, limit=3,
                key="id", codec=codec())
    assert [r["id"] for r in back.items] == [1, 2, 3]
    assert not back.has_prev

    last = page(data, cursor=page(data, limit=9, key="id",
                                  codec=codec()).next_cursor,
                limit=3, key="id", codec=codec())
    assert [r["id"] for r in last.items] == [10]
    assert not last.has_next and last.next_cursor is None
    assert last.to_dict()["items"] == [{"id": 10, "name": "u10"}]


def test_list_page_tuple_key_and_callable_and_scalars():
    data = [{"ts": 1, "id": 2}, {"ts": 1, "id": 3}, {"ts": 2, "id": 1}]
    first = page(data, limit=2, key=("ts", "id"), codec=codec())
    second = page(data, cursor=first.next_cursor, limit=2,
                  key=lambda r: (r["ts"], r["id"]), codec=codec())
    assert second.items == [{"ts": 2, "id": 1}]

    scalars = page([1, 2, 3], limit=2, secret=SECRET)
    assert scalars.items == [1, 2]
    assert page([1, 2, 3], cursor=scalars.next_cursor, secret=SECRET).items == [3]


def test_list_page_rejects_duplicates_and_unsorted():
    with pytest.raises(ValueError, match="duplicate"):
        page([{"id": 1}, {"id": 1}], key="id", codec=codec())
    with pytest.raises(ValueError, match="not sorted"):
        page([{"id": 2}, {"id": 1}], key="id", codec=codec())
    with pytest.raises(ValueError, match="secret"):
        page([1, 2])


def test_cursor_tamper_expiry_and_wrong_secret():
    data = rows()
    cursor = page(data, limit=3, key="id", codec=codec()).next_cursor
    body, sig = cursor.split(".")
    forged = body[:-2] + "AA." + sig
    with pytest.raises(InvalidCursor):
        page(data, cursor=forged, key="id", codec=codec())
    with pytest.raises(InvalidCursor):
        page(data, cursor=cursor, key="id",
             codec=CursorCodec("another-secret-16-chars!!"))
    with pytest.raises(InvalidCursor):
        page(data, cursor="not-a-cursor", key="id", codec=codec())
    with pytest.raises(InvalidCursor):
        page(data, cursor="x" * 5000, key="id", codec=codec())

    now = [1000.0]
    expiring = CursorCodec(SECRET, max_age=60, clock=lambda: now[0])
    cursor = page(data, limit=3, key="id", codec=expiring).next_cursor
    now[0] += 61
    with pytest.raises(InvalidCursor, match="expired"):
        page(data, cursor=cursor, key="id", codec=expiring)
    with pytest.raises(ValueError):
        CursorCodec("short")


def test_inserts_between_pages_do_not_shift_cursor():
    data = rows(6)
    first = page(data, limit=2, key="id", codec=codec())
    data.insert(0, {"id": 0, "name": "new"})  # offset paging would repeat id=2
    second = page(data, cursor=first.next_cursor, limit=2,
                  key="id", codec=codec())
    assert [r["id"] for r in second.items] == [3, 4]


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, grp TEXT,"
              " created INTEGER)")
    c.executemany("INSERT INTO users VALUES (?,?,?)",
                  [(i, "a" if i % 2 else "b", i // 3) for i in range(1, 21)])
    return c


def walk(conn, **kw):
    seen, cursor = [], None
    for _ in range(50):
        result = sqlite_page(conn, table="users", cursor=cursor,
                             codec=codec(), **kw)
        seen.extend(r["id"] for r in result.items)
        if not result.has_next:
            return seen, result
        cursor = result.next_cursor
    raise AssertionError("pagination did not terminate")


def test_sqlite_page_walk_with_tiebreaker(conn):
    # created ties every 3 rows; id breaks ties -> stable total order.
    seen, last = walk(conn, order_by=["created", "id"], limit=4)
    assert seen == list(range(1, 21))
    assert last.has_prev and not last.has_next


def test_sqlite_page_desc_where_and_prev(conn):
    seen, _ = walk(conn, order_by=[("id", "desc")], limit=6,
                   where="grp = ?", params=("a",))
    assert seen == [19, 17, 15, 13, 11, 9, 7, 5, 3, 1]

    first = sqlite_page(conn, table="users", order_by=["id"], limit=5,
                        codec=codec())
    second = sqlite_page(conn, table="users", order_by=["id"], limit=5,
                         cursor=first.next_cursor, codec=codec())
    back = sqlite_page(conn, table="users", order_by=["id"], limit=5,
                       cursor=second.prev_cursor, codec=codec())
    assert [r["id"] for r in back.items] == [1, 2, 3, 4, 5]
    assert back.has_next and not back.has_prev


def test_sqlite_page_narrow_columns_still_cursors(conn):
    first = sqlite_page(conn, table="users", columns=["grp"],
                        order_by=["id"], limit=3, codec=codec())
    assert all(set(r) == {"grp"} for r in first.items)
    second = sqlite_page(conn, table="users", columns=["grp"],
                         order_by=["id"], limit=3,
                         cursor=first.next_cursor, codec=codec())
    assert len(second.items) == 3


def test_sqlite_page_rejects_bad_identifiers_and_cursor_mismatch(conn):
    with pytest.raises(ValueError):
        sqlite_page(conn, table="users; DROP TABLE users",
                    order_by=["id"], codec=codec())
    with pytest.raises(ValueError):
        sqlite_page(conn, table="users", order_by=[("id", "sideways")],
                    codec=codec())
    cursor = sqlite_page(conn, table="users", order_by=["created", "id"],
                         limit=3, codec=codec()).next_cursor
    with pytest.raises(InvalidCursor):
        sqlite_page(conn, table="users", order_by=["id"], limit=3,
                    cursor=cursor, codec=codec())


def test_openapi_params_shape():
    params = openapi_params(default_limit=25, max_limit=50)
    assert [p["name"] for p in params] == ["limit", "cursor"]
    assert params[0]["schema"] == {"type": "integer", "minimum": 1,
                                   "maximum": 50, "default": 25}
    assert params[1]["in"] == "query"


def test_empty_page_after_deletes_still_has_prev_cursor():
    data = rows(6)
    cursor = page(data, limit=3, key="id", codec=codec()).next_cursor
    shrunk = rows(3)  # everything after the cursor was deleted
    result = page(shrunk, cursor=cursor, limit=3, key="id", codec=codec())
    assert result.items == [] and result.has_prev
    assert result.prev_cursor is not None
    back = page(shrunk, cursor=result.prev_cursor, limit=3,
                key="id", codec=codec())
    # Prev is anchored at the last seen row (exclusive, like any
    # prev cursor); its next_cursor leads back to row 3.
    assert [r["id"] for r in back.items] == [1, 2]
