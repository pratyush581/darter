"""CLI: darter run app:app, import-string errors, reload supervisor."""

from __future__ import annotations

import http.client
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import darter
from darter.cli import CliError, build_parser, load_app, main

REPO = os.getcwd()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(port: int, path: str = "/") -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _wait_body(port: int, needle: bytes, deadline_s: float = 20) -> bytes:
    deadline = time.time() + deadline_s
    last: object = None
    while time.time() < deadline:
        try:
            status, body = _get(port)
            if status == 200 and needle in body:
                return body
            last = (status, body)
        except OSError as exc:
            last = exc
        time.sleep(0.1)
    raise AssertionError(f"no {needle!r} from port {port}; last={last!r}")


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("PORT", None)
    env.pop("HOST", None)
    return env


def _write_app(directory: Path, version: str) -> None:
    (directory / "app.py").write_text(
        "import darter\n"
        "app = darter.App(docs=False)\n"
        "app.health_route()\n\n"
        "@app.get('/')\n"
        "async def index():\n"
        f"    return {{'version': {version!r}}}\n")


# -- parsing / import errors ---------------------------------------------------

def test_cli_parse_defaults_and_flags() -> None:
    args = build_parser().parse_args(["run", "app:app"])
    assert args.target == "app:app"
    assert args.host is None and args.port is None  # env/default later
    assert args.workers == 1 and args.reload is False
    args = build_parser().parse_args(
        ["run", "pkg.mod:make", "--host", "0.0.0.0", "--port", "9000",
         "--workers", "4", "--reload", "--factory", "--env", "prod"])
    assert (args.host, args.port, args.workers) == ("0.0.0.0", 9000, 4)
    assert args.reload and args.factory and args.env == "prod"


def test_cli_parse_rejects_bad_values() -> None:
    for argv in (["run", "app:app", "--port", "99999"],
                 ["run", "app:app", "--port", "abc"],
                 ["run", "app:app", "--workers", "0"],
                 ["run", "app:app", "--reload-interval", "0"]):
        with pytest.raises(SystemExit) as excinfo:
            build_parser().parse_args(argv)
        assert excinfo.value.code == 2


def test_load_app_module_alone_and_dotted(tmp_path, monkeypatch) -> None:
    _write_app(tmp_path, "v1")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("app", None)
    try:
        assert isinstance(load_app("app"), darter.App)       # attr=app
        assert isinstance(load_app("app:app"), darter.App)
    finally:
        sys.modules.pop("app", None)


def test_load_app_factory(tmp_path, monkeypatch) -> None:
    (tmp_path / "factorymod.py").write_text(
        "import darter\n"
        "def create():\n"
        "    return darter.App(docs=False)\n"
        "not_app = 42\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        assert isinstance(load_app("factorymod:create", factory=True),
                          darter.App)
        with pytest.raises(CliError, match="--factory"):
            load_app("factorymod:create")
        with pytest.raises(CliError, match="not a darter App"):
            load_app("factorymod:not_app")
    finally:
        sys.modules.pop("factorymod", None)


def test_load_app_clear_errors(tmp_path, monkeypatch) -> None:
    (tmp_path / "brokenmod.py").write_text("import no_such_dep_xyz\n")
    (tmp_path / "plainmod.py").write_text("x = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        with pytest.raises(CliError, match="no such module"):
            load_app("no_such_module_xyz:app")
        with pytest.raises(CliError, match="missing module 'no_such_dep_xyz'"):
            load_app("brokenmod:app")
        with pytest.raises(CliError, match="has no attribute 'app'"):
            load_app("plainmod:app")
        with pytest.raises(CliError, match="invalid target"):
            load_app("a:b:c")
        with pytest.raises(CliError, match="invalid module"):
            load_app("not a module:app")
    finally:
        sys.modules.pop("brokenmod", None)
        sys.modules.pop("plainmod", None)


def test_main_errors_return_2(capsys) -> None:
    assert main(["run", "no_such_module_xyz:app"]) == 2
    assert "darter: error:" in capsys.readouterr().err
    assert main(["run", "app:app", "--reload", "--workers", "2"]) == 2
    assert "--reload refuses" in capsys.readouterr().err
    assert main([]) == 2
    assert main(["--version"]) == 0
    assert "darter" in capsys.readouterr().out


def test_run_help_documents_reload_limits(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["run", "--help"])
    out = capsys.readouterr().out
    assert "development-only" in out
    assert "not" in out and "watched" in out


# -- real subprocess serve -------------------------------------------------------

def test_cli_serves_subprocess_module_alone(tmp_path) -> None:
    _write_app(tmp_path, "served")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "darter", "run", "app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=tmp_path, env=_env(),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        _wait_body(port, b"served")
        status, body = _get(port, "/healthz")
        assert status == 200 and b"ok" in body
    finally:
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0, out


def test_cli_reload_restarts_on_change(tmp_path) -> None:
    _write_app(tmp_path, "v1")
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "darter", "run", "app:app",
         "--host", "127.0.0.1", "--port", str(port),
         "--reload", "--reload-interval", "0.1"],
        cwd=tmp_path, env=_env(),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        _wait_body(port, b"v1")
        # Atomic replace, like an editor save.
        tmp_file = tmp_path / "app.py.tmp"
        _write_app(tmp_path, "v2-reloaded")
        os.replace(tmp_path / "app.py", tmp_file)
        os.replace(tmp_file, tmp_path / "app.py")
        _wait_body(port, b"v2-reloaded")
    finally:
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0, out
    # Supervisor took the child down with it: port is closed.
    with pytest.raises(OSError):
        _get(port)
