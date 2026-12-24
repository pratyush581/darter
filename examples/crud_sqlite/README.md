# CRUD example — notes API on sqlite3

REST CRUD with only the standard library for storage:

- `lifespan` opens/closes the DB; connection in `app.state`.
- Dataclass body validation (`NoteIn`) → 422 problem details on a bad
  body; missing notes → 404 problem details.
- Blocking sqlite3 calls go through `darter.runtime.run_blocking`.
- DB path from `$NOTES_DB` (default `notes.db` beside `app.py`;
  `:memory:` works, the smoke test uses a temp file).

```bash
python examples/crud_sqlite/app.py
# or: darter run app:app --app-dir examples/crud_sqlite --port 8000
curl -X POST localhost:8000/notes -H 'content-type: application/json' \
  -d '{"title": "first", "body": "hello"}'
curl localhost:8000/notes
curl localhost:8000/docs          # OpenAPI 3.1 / Swagger UI
python examples/crud_sqlite/smoke_test.py
```

One connection + lock, one process: with `workers=N` each worker would
need its own database file (or a client-server DB) — workers are
shared-nothing.
