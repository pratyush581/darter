"""CRUD notes API on stdlib sqlite3 — lifespan, validation, DI-free state.

- ``lifespan`` opens the database (path from ``$NOTES_DB``, default
  ``notes.db`` next to this file; ``:memory:`` works) and closes it on
  shutdown; the connection lives in ``app.state``.
- Request bodies are a validated dataclass (422 problem details on a
  bad body); missing notes are a 404 problem.
- sqlite3 is blocking, so every query goes through
  ``darter.runtime.run_blocking`` (worker thread) instead of stalling
  the event loop. One connection + a lock: fine for an example; a real
  service would use a pool (and one database per worker process, or a
  client-server DB — workers are shared-nothing).

Run:  python examples/crud_sqlite/app.py
  or: darter run app:app --app-dir examples/crud_sqlite --port 8000
Try:  curl -X POST localhost:8000/notes -H 'content-type: application/json' \
          -d '{"title": "first", "body": "hello"}'
      curl localhost:8000/notes
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

import darter
from darter.runtime import run_blocking

DB_PATH = os.environ.get(
    "NOTES_DB", str(Path(__file__).with_name("notes.db")))


@dataclass
class NoteIn:
    title: str
    body: str = ""


@contextlib.asynccontextmanager
async def lifespan(app: darter.App):
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notes ("
        "id INTEGER PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL)")
    conn.commit()
    yield {"db": conn, "db_lock": threading.Lock()}
    conn.close()


app = darter.App(title="notes", lifespan=lifespan)


def _query(sql: str, params: tuple = ()) -> list[dict]:
    with app.state["db_lock"]:
        rows = app.state["db"].execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def _write(sql: str, params: tuple = ()) -> int:
    with app.state["db_lock"]:
        cursor = app.state["db"].execute(sql, params)
        app.state["db"].commit()
        return cursor.lastrowid or cursor.rowcount


@app.post("/notes", status_code=201)  # status_code= documents OpenAPI;
async def create_note(note: NoteIn):  # the wire status comes from here:
    note_id = await run_blocking(
        _write, "INSERT INTO notes (title, body) VALUES (?, ?)",
        (note.title, note.body))
    return 201, {"id": note_id, "title": note.title, "body": note.body}


@app.get("/notes")
async def list_notes(limit: int = 50):
    return await run_blocking(
        _query, "SELECT id, title, body FROM notes ORDER BY id LIMIT ?",
        (limit,))


@app.get("/notes/{note_id}")
async def get_note(note_id: int):
    rows = await run_blocking(
        _query, "SELECT id, title, body FROM notes WHERE id = ?",
        (note_id,))
    if not rows:
        raise darter.NotFound(f"note {note_id} not found")
    return rows[0]


@app.put("/notes/{note_id}")
async def update_note(note_id: int, note: NoteIn):
    changed = await run_blocking(
        _write, "UPDATE notes SET title = ?, body = ? WHERE id = ?",
        (note.title, note.body, note_id))
    if not changed:
        raise darter.NotFound(f"note {note_id} not found")
    return {"id": note_id, "title": note.title, "body": note.body}


@app.delete("/notes/{note_id}")
async def delete_note(note_id: int):
    changed = await run_blocking(
        _write, "DELETE FROM notes WHERE id = ?", (note_id,))
    if not changed:
        raise darter.NotFound(f"note {note_id} not found")
    return None  # 204


if __name__ == "__main__":
    app.run("127.0.0.1", 8000)
