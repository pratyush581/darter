"""Command line: ``darter run app:app`` (also ``python -m darter run ...``).

No ``main.py`` and no ``app.run()`` call in user code required — point the
CLI at the module-level ``App`` and it serves it::

    darter run app:app --host 0.0.0.0 --port 8000 --workers 4
    darter run app            # attribute defaults to ``app``
    darter run app:create_app --factory
    darter run app:app --reload          # development only

Docker / ECS: ``CMD ["darter", "run", "app:app", "--host", "0.0.0.0",
"--port", "8000", "--workers", "2"]`` — SIGTERM from the orchestrator
drives the app's graceful shutdown (readiness flip, drain, hooks).

``--reload`` is a development convenience with honest limits: it polls
``*.py`` files under ``--app-dir`` (stdlib polling, no watcher
dependency) and restarts the whole server subprocess on change. It does
not watch templates/config/static assets, does not preserve connections
or in-flight requests across a restart (the old process gets SIGTERM
and drains per the app's shutdown settings, then is killed after a
grace period), follows no symlinked directories, and refuses
``--workers > 1``. Never use it in production.
"""

from __future__ import annotations

import argparse
import importlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

__all__ = ["CliError", "build_parser", "load_app", "main"]


class CliError(Exception):
    """A user-facing CLI error (bad target, bad import); exit code 2."""


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"port must be an integer: {value!r}") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(
            f"port must be between 0 and 65535: {port}")
    return port


def _positive_int(name: str) -> Any:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{name} must be an integer: {value!r}") from None
        if number < 1:
            raise argparse.ArgumentTypeError(f"{name} must be >= 1: {number}")
        return number

    return parse


def _positive_float(name: str) -> Any:
    def parse(value: str) -> float:
        try:
            number = float(value)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{name} must be a number: {value!r}") from None
        if number <= 0:
            raise argparse.ArgumentTypeError(f"{name} must be > 0: {number}")
        return number

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="darter",
        description="Darter web framework command line.")
    parser.add_argument("--version", action="store_true",
                        help="print the darter version and exit")
    subparsers = parser.add_subparsers(dest="command")
    run = subparsers.add_parser(
        "run",
        help="serve an app: darter run app:app",
        description="Serve a darter App identified by an import string "
                    "'module:attribute' (attribute defaults to 'app'; "
                    "dotted attributes like 'pkg.mod:app' and "
                    "'mod:factory.create' work). No main.py required.",
        epilog="Reload (--reload) is development-only: it polls *.py "
               "files under --app-dir and restarts the server subprocess "
               "on change. Templates/config/static files are not "
               "watched, connections and in-flight requests are not "
               "preserved across a restart, symlinked directories are "
               "not followed, and --workers > 1 is refused. "
               "Defaults: --host from $HOST or 127.0.0.1, --port from "
               "$PORT or 8000 (container-friendly).")
    run.add_argument("target",
                     help="import string: module[:attribute] "
                          "(attribute defaults to 'app')")
    run.add_argument("--host", default=None,
                     help="bind host (default: $HOST or 127.0.0.1; "
                          "use 0.0.0.0 in containers)")
    run.add_argument("--port", type=_port, default=None,
                     help="bind port (default: $PORT or 8000)")
    run.add_argument("--workers", type=_positive_int("workers"), default=1,
                     help="worker processes sharing the port via "
                          "SO_REUSEPORT (default: 1; state is per-worker)")
    run.add_argument("--factory", action="store_true",
                     help="the attribute is a callable returning the App; "
                          "call it with no arguments")
    run.add_argument("--env", default=None,
                     help="environment name; sets DARTER_ENV before the "
                          "app module is imported (env-wise config)")
    run.add_argument("--app-dir", default=".",
                     help="directory added to sys.path and watched by "
                          "--reload (default: current directory)")
    run.add_argument("--reload", action="store_true",
                     help="development only: restart the server when a "
                          "*.py file under --app-dir changes (polling)")
    run.add_argument("--reload-interval", type=_positive_float("reload-interval"),
                     default=0.5,
                     help="seconds between reload polls (default: 0.5)")
    return parser


def load_app(target: str, *, factory: bool = False) -> Any:
    """Resolve ``module[:attr]`` to a darter App, with clear errors."""
    from .app import App

    if not target or target.count(":") > 1:
        raise CliError(
            f"invalid target {target!r}: expected 'module' or "
            "'module:attribute' (e.g. 'app:app')")
    module_name, _, attr = target.partition(":")
    attr = attr or "app"
    if not module_name or not all(
            part.isidentifier() for part in module_name.split(".")):
        raise CliError(
            f"invalid module name in target {target!r}: {module_name!r}")
    if not all(part.isidentifier() for part in attr.split(".")):
        raise CliError(
            f"invalid attribute in target {target!r}: {attr!r}")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing == module_name or module_name.startswith(missing + "."):
            raise CliError(
                f"could not import module {module_name!r} "
                f"(from target {target!r}): no such module — run from "
                "the project directory or pass --app-dir") from exc
        raise CliError(
            f"importing {module_name!r} failed: it imports missing "
            f"module {missing!r} ({exc})") from exc
    except Exception as exc:  # noqa: BLE001 - import boundary, report clearly
        raise CliError(
            f"importing {module_name!r} failed: "
            f"{type(exc).__name__}: {exc}") from exc
    obj: Any = module
    walked: list[str] = []
    for part in attr.split("."):
        walked.append(part)
        if not hasattr(obj, part):
            raise CliError(
                f"module {module_name!r} has no attribute "
                f"{'.'.join(walked)!r} (from target {target!r}); "
                f"define it or fix the target, e.g. '{module_name}:app'")
        obj = getattr(obj, part)
    if factory:
        if not callable(obj):
            raise CliError(
                f"--factory target {target!r} is not callable: "
                f"{type(obj).__name__}")
        try:
            obj = obj()
        except Exception as exc:  # noqa: BLE001 - factory boundary
            raise CliError(
                f"factory {target!r} raised "
                f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(obj, App):
        hint = ("; pass --factory if it returns an App"
                if callable(obj) and not factory else "")
        raise CliError(
            f"target {target!r} is a {type(obj).__name__}, "
            f"not a darter App{hint}")
    return obj


def _resolve_host_port(args: argparse.Namespace) -> tuple[str, int]:
    host = args.host or os.environ.get("HOST") or "127.0.0.1"
    if args.port is not None:
        return host, args.port
    env_port = os.environ.get("PORT")
    if env_port:
        try:
            return host, _port(env_port)
        except argparse.ArgumentTypeError as exc:
            raise CliError(f"invalid $PORT: {exc}") from exc
    return host, 8000


def _serve(args: argparse.Namespace) -> int:
    app_dir = str(Path(args.app_dir).resolve())
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    if args.env:
        # Before import: App() reads DARTER_ENV at construction time.
        os.environ["DARTER_ENV"] = args.env
    host, port = _resolve_host_port(args)
    app = load_app(args.target, factory=args.factory)
    app.run(host, port, workers=args.workers)
    return 0


# -- reload supervisor -------------------------------------------------------
_SKIP_DIRS = {"__pycache__", "node_modules", "site-packages"}


def _snapshot(root: Path) -> dict[str, tuple[int, int, int]]:
    """{path: (inode, mtime_ns, size)} for *.py under root.

    Inode catches atomic-save replaces even when size and timestamp
    granularity would hide a same-size edit. No symlink dirs.
    """
    found: dict[str, tuple[int, int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            found[path] = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    return found


def _child_command(args: argparse.Namespace) -> list[str]:
    host, port = _resolve_host_port(args)
    command = [sys.executable, "-m", "darter", "run", args.target,
               "--host", host, "--port", str(port),
               "--workers", "1", "--app-dir", args.app_dir]
    if args.factory:
        command.append("--factory")
    if args.env:
        command += ["--env", args.env]
    return command


def _stop_child(child: subprocess.Popen[Any], grace: float = 5.0) -> None:
    if child.poll() is not None:
        return
    child.terminate()  # SIGTERM: app drains gracefully
    try:
        child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=grace)


def _run_reload(args: argparse.Namespace) -> int:
    root = Path(args.app_dir).resolve()
    if not root.is_dir():
        raise CliError(f"--app-dir is not a directory: {args.app_dir!r}")
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    stopping = False

    def on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, on_signal)
                for sig in (signal.SIGINT, signal.SIGTERM)}
    child: subprocess.Popen[Any] | None = None
    try:
        snapshot = _snapshot(root)
        child = subprocess.Popen(_child_command(args), env=env)
        print(f"darter: reload watching {root} (*.py, polling every "
              f"{args.reload_interval:g}s); Ctrl-C to stop",
              file=sys.stderr, flush=True)
        while not stopping:
            time.sleep(args.reload_interval)
            if stopping:
                break
            current = _snapshot(root)
            changed = current != snapshot
            if child.poll() is not None and not changed:
                # Child died (import error / crash): wait for a fix.
                continue
            if not changed:
                continue
            # Debounce: let a burst of writes settle before restarting.
            for _ in range(10):
                time.sleep(min(args.reload_interval, 0.2))
                settled = _snapshot(root)
                if settled == current:
                    break
                current = settled
            snapshot = current
            print("darter: change detected, restarting…",
                  file=sys.stderr, flush=True)
            _stop_child(child)
            if stopping:
                break
            child = subprocess.Popen(_child_command(args), env=env)
        return 0
    finally:
        if child is not None:
            _stop_child(child)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        from . import __version__

        print(f"darter {__version__}")
        return 0
    if args.command != "run":
        parser.print_help(sys.stderr)
        return 2
    try:
        if args.reload:
            if args.workers > 1:
                raise CliError(
                    "--reload refuses --workers > 1 (development only, "
                    "single process)")
            return _run_reload(args)
        return _serve(args)
    except CliError as exc:
        print(f"darter: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover - interactive Ctrl-C
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
