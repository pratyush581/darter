"""Structured logging, dead-easy and built in.

Zero-config: JSON lines to stdout, INFO level, async queue-backed sink
(no per-request sync stdout cost on the hot path). Customize in one line:

    app = darter.App(log_level="debug", log_format="pretty")
    # or env: DARTER_LOG_LEVEL=debug DARTER_LOG_FORMAT=pretty

Request context (contextvars): the framework binds request_id/method/
path at dispatch; bind your own fields once and every log line in the
same request flow — handler, DI, app.spawn background tasks, upstream
calls — carries them, isolated between concurrent requests:

    with app.logger.context(user_id=42):
        app.logger.info("charged", amount=9)
    # or, for the rest of the request:
    app.logger.bind_context(user_id=42)

Stdlib integration: ``darter.logs.get_logger("my.module")`` returns a
stdlib logger wired to the same formatter/handler, and
``darter.logs.stdlib_handler()`` can be attached to any stdlib logger.
Per-module levels: ``DARTER_LOG_LEVEL=darter=debug,my.module=warning``
or ``app.logger.set_level("debug", module="my.module")``.

Access logging is OFF by default (a line per request is expensive):
``App(access_log=True|0.1)``, config key, or ``DARTER_ACCESS_LOG``.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

__all__ = [
    "Level",
    "Logger",
    "access_log_from_env",
    "current_context",
    "format_record",
    "get_logger",
    "level_from_env",
    "log_context",
    "normalize_access_log",
    "set_context",
    "set_request_context",
    "stdlib_handler",
]

LEVELS = {"debug": 10, "info": 20, "warning": 30, "warn": 30,
          "error": 40, "critical": 50}
_SENSITIVE_FIELD = re.compile(
    r"password|passwd|secret|token|api[_-]?key|authorization|credential",
    re.IGNORECASE)
Level = int
AccessLogSetting = bool | float

# Fields bound for the current request/task flow.
_LOG_CONTEXT: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "darter_log_context", default={})


def _level_value(name: str) -> Level:
    return LEVELS.get(name.lower(), 20)


def normalize_access_log(value: Any) -> AccessLogSetting:
    """Validate an access-log setting from a param, config, or env var."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        rate = float(value)
    elif isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        try:
            rate = float(text)
        except ValueError as exc:
            raise ValueError(f"invalid access_log setting: {value!r}") from exc
    else:
        raise TypeError(f"invalid access_log setting: {value!r}")
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    return rate


def access_log_from_env() -> AccessLogSetting | None:
    """DARTER_ACCESS_LOG, or None when unset (caller applies its default)."""
    raw = os.environ.get("DARTER_ACCESS_LOG")
    return None if raw is None else normalize_access_log(raw)


def _parse_level_env(raw: str) -> tuple[Level, dict[str, Level]]:
    """'debug' or 'darter=debug,my.module=warning,info' (bare = root)."""
    root = 20
    modules: dict[str, Level] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            name, _, level = part.partition("=")
            modules[name.strip()] = _level_value(level.strip())
        else:
            root = _level_value(part)
    return root, modules


def level_from_env(default: str = "info") -> Level:
    root, _ = _parse_level_env(os.environ.get("DARTER_LOG_LEVEL", default))
    return root


def format_from_env(default: str = "json") -> str:
    fmt = os.environ.get("DARTER_LOG_FORMAT", default).lower()
    return fmt if fmt in ("json", "pretty") else "json"


def format_record(record: dict[str, Any], fmt: str = "json") -> str:
    if fmt == "pretty":
        fields = {k: v for k, v in record.items()
                  if k not in ("ts", "level", "logger", "event")}
        suffix = " ".join(f"{k}={v}" for k, v in fields.items())
        return (f"{record['ts']} {record['level'].upper():7} "
                f"{record['logger']} {record['event']}"
                + (f" {suffix}" if suffix else ""))
    return json.dumps(record, default=str)


class _QueueSink:
    """Async sink: records go to a bounded queue, a daemon thread writes
    them. Logging never blocks the request path on stdout; if the queue
    fills (stdout wedged), records drop instead of stalling handlers."""

    def __init__(self, fmt: str = "json", maxsize: int = 10_000) -> None:
        self.fmt = fmt
        self.dropped = 0
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize)
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="darter-log-writer")
        self._thread.start()

    def __call__(self, record: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        while True:
            record = self._queue.get()
            if record is None:
                return
            with contextlib.suppress(Exception):
                sys.stdout.write(format_record(record, self.fmt) + "\n")
                sys.stdout.flush()

    def flush(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.005)


class Logger:
    def __init__(self, name: str = "darter", level: Level = 20,
                 sink: Callable[[dict[str, Any]], None] | None = None,
                 fields: dict[str, Any] | None = None,
                 fmt: str | None = None,
                 module_levels: dict[str, Level] | None = None) -> None:
        self.name = name
        self.level = level
        self.fields: dict[str, Any] = dict(fields) if fields else {}
        self.fmt = fmt or format_from_env()
        self._module_levels = dict(module_levels or {})
        if sink is None:
            _, env_modules = _parse_level_env(
                os.environ.get("DARTER_LOG_LEVEL", ""))
            self._module_levels.update(env_modules)
            sink = _QueueSink(self.fmt)
        self._sink = sink

    # -- configuration ------------------------------------------------------
    def bind(self, **fields: Any) -> Logger:
        """New logger with extra fields on every line it emits."""
        return Logger(self.name, self.level, self._sink,
                      fields={**self.fields, **fields}, fmt=self.fmt,
                      module_levels=self._module_levels)

    def set_level(self, level: str | Level,
                  module: str | None = None) -> None:
        value = _level_value(level) if isinstance(level, str) else level
        if module:
            self._module_levels[module] = value
        else:
            self.level = value

    def set_format(self, fmt: str) -> None:
        self.fmt = fmt if fmt in ("json", "pretty") else "json"
        if isinstance(self._sink, _QueueSink):
            self._sink.fmt = self.fmt

    def enabled_for(self, level: Level) -> bool:
        effective = self.level
        # Longest matching module prefix wins.
        best = -1
        for module, module_level in self._module_levels.items():
            if self.name == module or self.name.startswith(module + "."):
                if len(module) > best:
                    best = len(module)
                    effective = module_level
        return level >= effective

    def flush(self) -> None:
        if isinstance(self._sink, _QueueSink):
            self._sink.flush()

    # -- request context ------------------------------------------------------
    @contextlib.contextmanager
    def context(self, **fields: Any) -> Iterator[Logger]:
        """Bind fields for this block (and tasks spawned inside it)."""
        token = _LOG_CONTEXT.set({**_LOG_CONTEXT.get(), **fields})
        try:
            yield self
        finally:
            _LOG_CONTEXT.reset(token)

    def bind_context(self, **fields: Any) -> None:
        """Bind fields for the rest of the current request/task flow."""
        _LOG_CONTEXT.set({**_LOG_CONTEXT.get(), **fields})

    # -- emitting ----------------------------------------------------------
    def log(self, level: str, event: str, **fields: Any) -> None:
        value = _level_value(level)
        if not self.enabled_for(value):
            return
        now = time.time()
        record: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now))
            + f".{int((now % 1) * 1000):03d}Z",
            "level": level,
            "logger": self.name,
            "event": event,
        }
        record.update(_LOG_CONTEXT.get())
        record.update(self.fields)
        record.update(fields)
        # Secrets never reach stdout/CloudWatch: redact values whose
        # field name looks credential-bearing.
        for key in list(record):
            if _SENSITIVE_FIELD.search(key):
                record[key] = "***"
        # Never let logging kill a request.
        with contextlib.suppress(Exception):
            self._sink(record)

    def debug(self, event: str, **fields: Any) -> None:
        self.log("debug", event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self.log("info", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self.log("warning", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self.log("error", event, **fields)

    def critical(self, event: str, **fields: Any) -> None:
        self.log("critical", event, **fields)


def current_context() -> dict[str, Any]:
    """Snapshot of fields bound in the current flow (for spawn)."""
    return dict(_LOG_CONTEXT.get())


def set_context(fields: dict[str, Any]) -> None:
    _LOG_CONTEXT.set(dict(fields))


def set_request_context(request_id: str, method: str, path: str) -> None:
    """Bind the per-request fields dispatch sets on every request.
    Same dict set_context would build, without the defensive copy
    (the dict is created here and owned by the context)."""
    _LOG_CONTEXT.set(
        {"request_id": request_id, "method": method, "path": path})


def log_context(**fields: Any) -> Any:
    """Module-level shortcut: ``with log_context(user_id=42): ...``"""
    return Logger().context(**fields)


# -- stdlib integration -------------------------------------------------------

class _DarterHandler(logging.Handler):
    """Stdlib handler emitting darter-formatted records (with context)."""

    def __init__(self, fmt: str | None = None,
                 sink: Callable[[dict[str, Any]], None] | None = None) -> None:
        super().__init__()
        self._fmt = fmt or format_from_env()
        self._sink = sink or _QueueSink(self._fmt)

    def emit(self, record: logging.LogRecord) -> None:
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S",
                                time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        entry.update(_LOG_CONTEXT.get())
        if record.exc_info:
            entry["exc"] = logging.Formatter().formatException(record.exc_info)
        with contextlib.suppress(Exception):
            self._sink(entry)


def stdlib_handler(fmt: str | None = None) -> logging.Handler:
    """Attach to any stdlib logger: ``logging.getLogger().addHandler(
    darter.logs.stdlib_handler())``."""
    return _DarterHandler(fmt)


def get_logger(name: str = "darter") -> logging.Logger:
    """Stdlib logger pre-wired to darter's formatter/sink. Calling this
    repeatedly for the same name does not stack handlers."""
    logger = logging.getLogger(name)
    if not any(isinstance(h, _DarterHandler) for h in logger.handlers):
        logger.addHandler(_DarterHandler())
        logger.setLevel(logging.DEBUG)  # darter level filtering applies
        logger.propagate = False
    return logger
