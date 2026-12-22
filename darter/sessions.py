"""Event-sourced chat sessions.

Every session is an append-only log of events (agent tokens, tool calls,
status). Connection drops do not lose anything: a client reconnects, sends
its cursor (last sequence number it saw) and replays everything after it.
This IS the pause/resume/continue story for websockets and SSE, and it is
what makes sessions survive worker death and deploys.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

__all__ = ["SessionEvent", "SessionStore"]


@dataclass
class SessionEvent:
    seq: int
    type: str
    data: Any
    ts: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "type": self.type, "data": self.data, "ts": self.ts}


class SessionStore:
    """In-memory append-only session log.

    The append hook (`persist`) is where a real backend (Redis stream,
    Postgres, file) plugs in for cross-process/cross-worker durability; the
    in-memory store is correct within one worker and honest about it.
    """

    def __init__(self, persist: Optional[Any] = None) -> None:
        self._sessions: dict[str, list[SessionEvent]] = {}
        self._next_seq: dict[str, int] = {}
        self.persist = persist

    def append(self, session_id: str, type_: str, data: Any) -> SessionEvent:
        seq = self._next_seq.get(session_id, 0) + 1
        self._next_seq[session_id] = seq
        event = SessionEvent(seq=seq, type=type_, data=data)
        self._sessions.setdefault(session_id, []).append(event)
        if self.persist is not None:
            self.persist(session_id, event)
        return event

    def events(self, session_id: str, after_seq: int = 0) -> list[SessionEvent]:
        return [e for e in self._sessions.get(session_id, ()) if e.seq > after_seq]

    def last_seq(self, session_id: str) -> int:
        return self._next_seq.get(session_id, 0)

    def trim_before(self, session_id: str, seq: int) -> int:
        """Drop events at or below seq; returns how many were removed."""
        events = self._sessions.get(session_id)
        if not events:
            return 0
        kept = [e for e in events if e.seq > seq]
        removed = len(events) - len(kept)
        self._sessions[session_id] = kept
        return removed
