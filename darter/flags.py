"""Feature flags: config/env defined, targeted, %-rolled out, killable.

    from darter.flags import Flags

    flags = Flags({
        "new_checkout": {"rollout": 25, "tenants": ["acme"]},
        "beta_search": True,
        "old_report": {"enabled": False},
    })

    if flags.is_enabled("new_checkout", tenant="acme", user="u42"):
        ...
    # tenant defaults to the tenancy contextvar when omitted.

    @app.get("/beta")
    @flags.guard("beta_search")        # 404 while the flag is off
    async def beta(request): ...

Definitions: ``True``/``False``, a percent number, or a dict with
``enabled`` (default True), ``rollout`` (0-100), ``tenants``/``users``
(allowlists — always on for them), ``deny_tenants``/``deny_users``
(always off), ``killed`` (per-flag kill switch). Resolution order:
global kill switch > per-flag kill > deny lists > allow lists >
``enabled=False`` > rollout bucket > on. Unknown flags are off
(``unknown_default=True`` to flip — rarely wise).

Rollout is deterministic: ``sha256("flag:subject") % 10000 / 100``
against the percent, subject = user if given else tenant. Same
subject, same answer, every worker, every restart — and raising the
percent only ever adds subjects. A partial rollout with no subject
(user/tenant) is off: there is nobody to bucket.

Env overrides win over config: ``DARTER_FLAG_NEW_CHECKOUT=off|on|50%|kill``
(prefix configurable; flag name upper-cased, ``-`` -> ``_``). A JSON
object value replaces the definition wholesale. ``flags.reload()``
re-reads env (and an optional ``source``: a JSON file path or a
callable returning definitions) and swaps atomically — in-flight
evaluations see the old or new set, never a mix. ``flags.kill()`` /
``flags.unkill()`` flip the global kill switch in-process.

Production notes: definitions are per-process. On ECS, ship them in
the task definition env / config file and roll the service (or call
``reload()`` from your own admin hook) to change them — every worker
and task must reload; there is no cross-process broadcast. Env
kill-switch (``DARTER_FLAG_X=kill`` + redeploy) is the durable lever;
in-process ``kill()`` only affects the worker that received it.
Metrics are per-process counters keyed by defined flag names only
(unknown-flag evaluations aggregate into one counter, so attacker-chosen
names cannot grow memory); flag count is capped (``max_flags``).
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import NotFound
from .http import Request

__all__ = ["Flag", "Flags"]

_FLAG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TRUE = {"1", "true", "yes", "on", "enabled"}
_FALSE = {"0", "false", "no", "off", "disabled"}


@dataclass(frozen=True)
class Flag:
    name: str
    enabled: bool = True
    rollout: float = 100.0
    tenants: frozenset = field(default_factory=frozenset)
    users: frozenset = field(default_factory=frozenset)
    deny_tenants: frozenset = field(default_factory=frozenset)
    deny_users: frozenset = field(default_factory=frozenset)
    killed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "enabled": self.enabled,
                "rollout": self.rollout, "tenants": sorted(self.tenants),
                "users": sorted(self.users),
                "deny_tenants": sorted(self.deny_tenants),
                "deny_users": sorted(self.deny_users),
                "killed": self.killed}


def _coerce(name: str, raw: Any) -> Flag:
    if isinstance(raw, Flag):
        return Flag(name, raw.enabled, raw.rollout, raw.tenants, raw.users,
                    raw.deny_tenants, raw.deny_users, raw.killed)
    if isinstance(raw, bool):
        return Flag(name, enabled=raw)
    if isinstance(raw, (int, float)):
        return Flag(name, rollout=_percent(raw, name))
    if isinstance(raw, Mapping):
        def names(key: str) -> frozenset:
            value = raw.get(key) or ()
            if isinstance(value, str):
                value = [value]
            return frozenset(str(v) for v in list(value)[:10_000])

        return Flag(
            name,
            enabled=bool(raw.get("enabled", True)),
            rollout=_percent(raw.get("rollout", 100.0), name),
            tenants=names("tenants"), users=names("users"),
            deny_tenants=names("deny_tenants"),
            deny_users=names("deny_users"),
            killed=bool(raw.get("killed", False)))
    raise TypeError(f"flag {name!r}: definition must be bool, percent, "
                    f"or dict, got {type(raw).__name__}")


def _percent(value: Any, name: str) -> float:
    try:
        percent = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"flag {name!r}: rollout must be a number") from exc
    if not 0.0 <= percent <= 100.0:
        raise ValueError(f"flag {name!r}: rollout {percent} outside 0-100")
    return percent


def _bucket(flag: str, subject: str) -> float:
    digest = hashlib.sha256(f"{flag}:{subject}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % 10_000 / 100.0


class Flags:
    """Thread-safe flag registry with atomic reload."""

    def __init__(self, definitions: Mapping[str, Any] | None = None, *,
                 env_prefix: str = "DARTER_FLAG_",
                 environ: Mapping[str, str] | None = None,
                 source: Any = None,
                 unknown_default: bool = False,
                 max_flags: int = 1000) -> None:
        if max_flags < 1:
            raise ValueError("max_flags must be >= 1")
        self.env_prefix = env_prefix
        self._environ = environ  # None = live os.environ at reload time
        self.source = source
        self.unknown_default = unknown_default
        self.max_flags = max_flags
        self._lock = threading.Lock()
        self._killed = False
        self._generation = 0
        self._evals: dict[str, dict[str, int]] = {}
        self._unknown_evals = 0
        self._base = dict(definitions or {})
        self._flags: dict[str, Flag] = {}
        self._install(self._base)

    # -- loading ------------------------------------------------------------
    def _from_source(self) -> dict[str, Any]:
        if self.source is None:
            return {}
        if callable(self.source):
            data = self.source()
        else:  # path to a JSON file: {"flag": {...}, ...}
            with open(str(self.source), encoding="utf-8") as handle:
                data = json.load(handle)
        if not isinstance(data, Mapping):
            raise ValueError("flag source must produce a mapping")
        return dict(data)

    def _env_overrides(self, known: Mapping[str, Any]) -> dict[str, Any]:
        environ = os.environ if self._environ is None else self._environ
        overrides: dict[str, Any] = {}
        names = {name.upper().replace("-", "_"): name for name in known}
        for key, raw in environ.items():
            if not key.startswith(self.env_prefix):
                continue
            suffix = key[len(self.env_prefix):]
            name = names.get(suffix, suffix.lower())
            if not _FLAG_NAME.fullmatch(name):
                continue
            value = raw.strip()
            lowered = value.lower()
            if lowered in _TRUE:
                overrides[name] = True
            elif lowered in _FALSE:
                overrides[name] = False
            elif lowered == "kill":
                overrides[name] = {"enabled": True, "killed": True}
            elif lowered.endswith("%"):
                overrides[name] = _percent(lowered[:-1], name)
            elif value.startswith("{"):
                overrides[name] = json.loads(value)
            else:
                raise ValueError(f"{key}: expected on/off/<n>% /kill/JSON, "
                                 f"got {raw!r}")
        return overrides

    def _install(self, definitions: Mapping[str, Any]) -> None:
        merged = {**definitions, **self._from_source()}
        merged.update(self._env_overrides(merged))
        if len(merged) > self.max_flags:
            raise ValueError(f"flag count {len(merged)} exceeds "
                             f"max_flags={self.max_flags}")
        flags: dict[str, Flag] = {}
        for name, raw in merged.items():
            if not _FLAG_NAME.fullmatch(str(name)):
                raise ValueError(f"invalid flag name: {name!r}")
            flags[str(name)] = _coerce(str(name), raw)
        with self._lock:
            self._flags = flags
            self._generation += 1
            self._evals = {name: self._evals.get(
                name, {"enabled": 0, "disabled": 0}) for name in flags}

    def reload(self, definitions: Mapping[str, Any] | None = None) -> int:
        """Re-read source + env (and replace base definitions if given).

        Returns the new generation. On a bad definition the old set
        stays installed and the error propagates.
        """
        if definitions is not None:
            self._base = dict(definitions)
        self._install(self._base)
        return self._generation

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> Flags:
        """Build from a config tree: ``config["flags"]`` or the dict itself."""
        definitions = config.get("flags", config) \
            if isinstance(config, Mapping) else config
        return cls(definitions, **kwargs)

    # -- kill switch ----------------------------------------------------------
    def kill(self) -> None:
        """Global kill switch: every flag off, this process only."""
        with self._lock:
            self._killed = True

    def unkill(self) -> None:
        with self._lock:
            self._killed = False

    @property
    def killed(self) -> bool:
        return self._killed

    # -- evaluation -----------------------------------------------------------
    def is_enabled(self, name: str, *, tenant: str | None = None,
                   user: str | None = None) -> bool:
        if tenant is None:
            from .tenancy import current_tenant_id

            tenant = current_tenant_id()
        with self._lock:
            flag = self._flags.get(name)
            killed = self._killed
            if flag is None:
                self._unknown_evals += 1
                return self.unknown_default and not killed
            result = self._evaluate(flag, killed, tenant, user)
            self._evals[name]["enabled" if result else "disabled"] += 1
            return result

    @staticmethod
    def _evaluate(flag: Flag, global_killed: bool,
                  tenant: str | None, user: str | None) -> bool:
        if global_killed or flag.killed:
            return False
        if (tenant and tenant in flag.deny_tenants) or \
                (user and user in flag.deny_users):
            return False
        if (tenant and tenant in flag.tenants) or \
                (user and user in flag.users):
            return True
        if not flag.enabled or flag.rollout <= 0:
            return False
        if flag.rollout >= 100:
            return True
        subject = user or tenant
        if not subject:
            return False
        return _bucket(flag.name, str(subject)) < flag.rollout

    def require(self, name: str, **context: Any) -> None:
        """Raise 404 unless the flag is on (hide unreleased features)."""
        if not self.is_enabled(name, **context):
            raise NotFound("not found")

    def guard(self, name: str, *, user_resolver: Any = None) -> Any:
        """Decorator for handlers (sync or async): 404 while off.

        Tenant comes from the tenancy contextvar; user from
        ``user_resolver(request)`` or ``request.state["auth"]`` dict
        ``sub``/``id`` when the handler takes a request.
        """
        def decorator(handler: Any) -> Any:
            def check(args: tuple, kwargs: dict) -> None:
                request = kwargs.get("request") or next(
                    (a for a in args if isinstance(a, Request)), None)
                user = None
                if user_resolver is not None and request is not None:
                    user = user_resolver(request)
                elif request is not None:
                    auth = request.state.get("auth")
                    if isinstance(auth, Mapping):
                        user = auth.get("sub") or auth.get("id")
                self.require(name, user=str(user) if user else None)

            if inspect.iscoroutinefunction(handler):
                @functools.wraps(handler)
                async def async_wrapped(*args: Any, **kwargs: Any) -> Any:
                    check(args, kwargs)
                    return await handler(*args, **kwargs)

                return async_wrapped

            @functools.wraps(handler)
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                check(args, kwargs)
                return handler(*args, **kwargs)

            return wrapped

        return decorator

    # -- introspection --------------------------------------------------------
    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._flags)

    def snapshot(self) -> dict[str, Any]:
        """Admin-safe view: definitions + kill state + generation."""
        with self._lock:
            return {"killed": self._killed, "generation": self._generation,
                    "flags": {name: flag.to_dict()
                              for name, flag in sorted(self._flags.items())}}

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            return {"generation": self._generation, "killed": self._killed,
                    "unknown_evals": self._unknown_evals,
                    "evals": {name: dict(counts)
                              for name, counts in self._evals.items()}}
