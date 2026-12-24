"""Structured logging.

Zero-dependency JSON-lines logger with levels, bound fields and a pluggable
sink.

Access logging is OFF by default: a synchronous JSON line to stdout on every
request can halve throughput, so the app only emits the per-request
``request`` line when opted in via ``App(access_log=True)`` (every request),
``App(access_log=0.1)`` (sample 1 in 10), a config ``access_log`` key, or
``DARTER_ACCESS_LOG=1`` / ``=0.1`` in the environment. Error and lifecycle
lines are always emitted (subject to the log level). The default sink writes
synchronously; pass ``App(log_sink=...)`` with a queue-backed callable to
move that cost off the request path.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Callable
from typing import Any

__all__ = ["Level", "Logger", "access_log_from_env", "normalize_access_log"]

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
Level = int
# True = log every request, False = never, float in (0, 1) = sample rate.
AccessLogSetting = bool | float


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


class Logger:
    def __init__(self, name: str = "darter", level: Level = 20,
                 sink: Callable[[dict[str, Any]], None] | None = None,
                 fields: dict[str, Any] | None = None) -> None:
        self.name = name
        self.level = level
        self.fields: dict[str, Any] = dict(fields) if fields else {}
        self._sink = sink or self._default_sink

    # -- plumbing ----------------------------------------------------------
    @staticmethod
    def _default_sink(record: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(record, default=str) + "\n")

    def bind(self, **fields: Any) -> Logger:
        return Logger(self.name, self.level, self._sink,
                      fields={**self.fields, **fields})

    def set_level(self, level: str | Level) -> None:
        self.level = _level_value(level) if isinstance(level, str) else level

    def enabled_for(self, level: Level) -> bool:
        return level >= self.level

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
        record.update(self.fields)
        record.update(fields)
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


def level_from_env(default: str = "info") -> Level:
    return _level_value(os.environ.get("DARTER_LOG_LEVEL", default))
