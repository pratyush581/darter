"""Smoke test: python examples/crud_sqlite/smoke_test.py (also pytest)."""
import importlib.util
import os
import sys
import tempfile

os.environ.setdefault(
    "NOTES_DB", os.path.join(tempfile.mkdtemp(), "notes.db"))

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
_spec = importlib.util.spec_from_file_location(
    f"example_{os.path.basename(_HERE)}_app", os.path.join(_HERE, "app.py"))
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module  # dataclasses resolve via sys.modules
_spec.loader.exec_module(_module)
app = _module.app
from darter.testing import TestClient  # noqa: E402


def run_checks() -> None:
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        created = client.post("/notes",
                              json={"title": "first", "body": "hello"})
        assert created.status_code == 201, created.text
        note_id = created.json()["id"]
        assert client.get("/notes").json() == [
            {"id": note_id, "title": "first", "body": "hello"}]
        assert client.get(f"/notes/{note_id}").json()["title"] == "first"
        updated = client.put(f"/notes/{note_id}",
                             json={"title": "renamed"})
        assert updated.json() == {"id": note_id, "title": "renamed",
                                  "body": ""}
        # Validation + problem details.
        bad = client.post("/notes", json={"body": "no title"})
        assert bad.status_code == 422, bad.text
        missing = client.get("/notes/99999")
        assert missing.status_code == 404
        assert missing.headers["content-type"] == \
            "application/problem+json"
        assert client.delete(f"/notes/{note_id}").status_code == 204
        assert client.get("/notes").json() == []


if __name__ == "__main__":
    run_checks()
    print("crud_sqlite example smoke: ok")
