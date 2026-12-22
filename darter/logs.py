"""Structured, per-request logging.

Zero-dependency JSON-lines logger with levels, bound fields and a pluggable
sink. Per request, the app binds request_id / method / path and emits a single
access line with status and duration when the response finishes.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Callable, Optional

__all__ = ["Logger", "Level"]

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
Level = int


def _level_value(name: str) -> Level:
    return LEVELS.get(name.lower(), 20)


class Logger:
    def __init__(self, name: str = "darter", level: Level = 20,
                 sink: Optional[Callable[[dict[str, Any]], None]] = None) -> None:
        self.name = name
        self.level = level
        self.fields: dict[str, Any] = {}
        self._sink = sink or self._default_sink

    # -- plumbing ----------------------------------------------------------
    @staticmethod
    def _default_sink(record: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(record, default=str) + "\n")

    def bind(self, **fields: Any) -> "Logger":
        child = Logger(self.name, self.level, self._sink)
        child.fields = {**self.fields, **fields}
        return child

    def set_level(self, level: str | Level) -> None:
        self.level = _level_value(level) if isinstance(level, str) else level

    def enabled_for(self, level: Level) -> bool:
        return level >= self.level

    # -- emitting ----------------------------------------------------------
    def log(self, level: str, event: str, **fields: Any) -> None:
        value = _level_value(level)
        if not self.enabled_for(value):
            return
        record: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            + f".{int((time.time() % 1) * 1000):03d}Z",
            "level": level,
            "logger": self.name,
            "event": event,
        }
        record.update(self.fields)
        record.update(fields)
        try:
            self._sink(record)
        except Exception:  # never let logging kill a request
            pass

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
