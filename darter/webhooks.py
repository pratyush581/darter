"""Outbound webhooks: signed, retried, dead-lettered deliveries.

Sending a webhook is easy; sending one *safely* is the work:

* **Signed** — every delivery carries
  ``X-Darter-Signature: t=<unix>,v1=<hmac-sha256>`` over
  ``"<timestamp>.<body>"`` so the receiver can prove it came from
  you and was not replayed later (:func:`verify` is the receiver
  side, ready to paste into their docs).
* **Retried** on network errors, ``408``, ``429`` and ``5xx`` with a
  bounded schedule; other ``4xx`` are permanent and stop at once.
* **Dead-lettered + logged** in bounded in-memory structures with
  metrics, so a broken receiver is visible instead of silent.

Durability note: this dispatcher is in-process.  For deliveries that
must survive a restart, enqueue a job (``darter.jobs``) whose handler
calls :meth:`WebhookDispatcher.deliver` — the queue provides the
persistence, this module provides signing/retry/DLQ semantics.

Beginner shape::

    from darter.webhooks import WebhookDispatcher

    hooks = WebhookDispatcher()
    delivery = await hooks.deliver(
        "https://example.com/hooks", event="order.paid",
        payload={"order_id": 42}, secret=endpoint_secret)
    assert delivery.status == "delivered"   # or "dead" after retries
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlparse

__all__ = [
    "Delivery",
    "WebhookDispatcher",
    "sign",
    "verify",
]

_MAX_PAYLOAD_BYTES = 256 * 1024
_RETRYABLE = frozenset({408, 429})
_DEFAULT_SCHEDULE = (5.0, 30.0, 120.0, 600.0, 1800.0)  # between attempts

# sender(url, headers, body) -> status | (status, headers, body)
Sender = Callable[[str, dict[str, str], bytes], Any]


def sign(secret: bytes | str, body: bytes, timestamp: int) -> str:
    """The ``v1`` signature hex for ``"<timestamp>.<body>"``."""
    key = secret.encode() if isinstance(secret, str) else bytes(secret)
    msg = str(timestamp).encode() + b"." + body
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify(secret: bytes | str, body: bytes, signature_header: str, *,
           tolerance: float = 300.0, now: float | None = None) -> bool:
    """Receiver-side check for ``X-Darter-Signature``.

    Rejects bad signatures *and* stale timestamps (outside
    ``tolerance`` seconds, default 5 minutes) so a captured delivery
    cannot be replayed tomorrow.  Constant-time comparison.  Verify
    against the **raw request body bytes** — re-serialised JSON will
    not match.
    """
    try:
        parts = dict(p.split("=", 1) for p in signature_header.split(","))
        timestamp = int(parts["t"])
        given = parts["v1"]
    except Exception:  # noqa: BLE001 - any malformed header is a no
        return False
    if abs((time.time() if now is None else now) - timestamp) > tolerance:
        return False
    return hmac.compare_digest(given, sign(secret, body, timestamp))


@dataclass
class Delivery:
    id: str
    url: str
    event: str
    payload: Any
    status: str = "pending"     # pending | delivered | dead
    attempts: int = 0
    last_status: int | None = None
    last_error: str | None = None
    created_at: float = 0.0
    next_attempt_at: float | None = None
    delivered_at: float | None = None
    # Retained so scheduled retries can re-sign the identical body.
    _secret: str = field(default="", repr=False)
    _body: bytes = field(default=b"", repr=False)
    _headers: dict[str, str] = field(default_factory=dict, repr=False)


class WebhookDispatcher:
    """Deliver webhooks with signing, retries, DLQ and metrics.

    ``sender`` is injectable for tests: ``async/sync (url, headers,
    body) -> status`` (or ``(status, headers, body)``).  The default
    sender is stdlib urllib in a thread, ``timeout`` seconds, no
    redirect following (a 3xx is a delivery failure, not a success),
    response body read bounded to 64 KiB and discarded.

    ``retry_schedule`` = delays *between* attempts; total attempts =
    ``len(schedule) + 1`` unless ``max_attempts`` caps it lower.
    ``log_limit``/``dlq_limit`` bound memory.  ``sleeper`` is
    injectable so tests do not actually sleep.
    """

    def __init__(self, sender: Sender | None = None, *,
                 retry_schedule: tuple[float, ...] = _DEFAULT_SCHEDULE,
                 max_attempts: int | None = None, timeout: float = 10.0,
                 log_limit: int = 1000, dlq_limit: int = 1000,
                 clock: Callable[[], float] = time.time,
                 sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep
                 ) -> None:
        if any(d < 0 for d in retry_schedule):
            raise ValueError("retry_schedule delays must be >= 0")
        self._sender = sender
        self.retry_schedule = tuple(retry_schedule)
        self.max_attempts = max_attempts or (len(self.retry_schedule) + 1)
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.timeout = timeout
        self._clock = clock
        self._sleeper = sleeper
        self.log: deque[Delivery] = deque(maxlen=max(1, log_limit))
        self.dead_letters: deque[Delivery] = deque(maxlen=max(1, dlq_limit))
        self._pending: list[Delivery] = []
        self._due_lock = asyncio.Lock()
        self.metrics: dict[str, int] = {
            "attempted": 0, "delivered": 0, "dead": 0, "retried": 0}

    # -- public API ---------------------------------------------------
    async def deliver(self, url: str, *, event: str, payload: Any,
                      secret: str, delivery_id: str | None = None,
                      headers: Mapping[str, str] | None = None) -> Delivery:
        """Deliver now, retrying inline per the schedule.  Returns the
        final :class:`Delivery` (``delivered`` or ``dead``).  Use
        :meth:`enqueue` + :meth:`process_due` to avoid blocking the
        caller on retry delays."""
        delivery = self._new(url, event, payload, secret, delivery_id, headers)
        while True:
            outcome = await self._attempt(delivery)
            if outcome != "retry":
                return delivery
            delay = self._delay_for(delivery.attempts)
            self.metrics["retried"] += 1
            await self._sleeper(delay)

    def enqueue(self, url: str, *, event: str, payload: Any, secret: str,
                delivery_id: str | None = None,
                headers: Mapping[str, str] | None = None) -> Delivery:
        """Queue a delivery for :meth:`process_due` (non-blocking)."""
        delivery = self._new(url, event, payload, secret, delivery_id, headers)
        delivery.next_attempt_at = self._clock()
        self._pending.append(delivery)
        return delivery

    async def process_due(self) -> int:
        """Attempt every due pending delivery once; reschedule or
        dead-letter as needed.  Returns attempts made.  Call from a
        scheduled job / loop, or use :meth:`run_forever`."""
        async with self._due_lock:
            return await self._process_due_locked()

    async def _process_due_locked(self) -> int:
        now = self._clock()
        due = [d for d in self._pending
               if d.next_attempt_at is not None and d.next_attempt_at <= now]
        for delivery in due:
            self._pending.remove(delivery)
            outcome = await self._attempt(delivery)
            if outcome == "retry":
                self.metrics["retried"] += 1
                delivery.next_attempt_at = (
                    self._clock() + self._delay_for(delivery.attempts))
                self._pending.append(delivery)
        return len(due)

    async def run_forever(self, *, poll_interval: float = 1.0,
                          stop: asyncio.Event | None = None) -> None:
        """Loop :meth:`process_due` until ``stop`` is set."""
        stop = stop or asyncio.Event()
        while not stop.is_set():
            await self.process_due()
            try:
                await asyncio.wait_for(stop.wait(), poll_interval)
            except (TimeoutError, asyncio.TimeoutError):
                pass

    @property
    def pending(self) -> list[Delivery]:
        return list(self._pending)

    # -- internals ----------------------------------------------------
    def _new(self, url: str, event: str, payload: Any, secret: str,
             delivery_id: str | None,
             headers: Mapping[str, str] | None) -> Delivery:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"webhook url must be http(s)://..., got {url!r}")
        if not secret:
            raise ValueError("webhook secret is required (unsigned "
                             "deliveries cannot be authenticated)")
        if not event or len(event) > 200:
            raise ValueError("event must be 1..200 chars")
        body = json.dumps(payload, separators=(",", ":"),
                          ensure_ascii=False).encode()
        if len(body) > _MAX_PAYLOAD_BYTES:
            raise ValueError(f"payload exceeds {_MAX_PAYLOAD_BYTES} bytes")
        extra = {str(k): str(v) for k, v in (headers or {}).items()}
        for reserved in ("x-darter-signature", "x-darter-event",
                         "x-darter-delivery", "content-type"):
            extra = {k: v for k, v in extra.items()
                     if k.lower() != reserved}
        delivery = Delivery(
            id=delivery_id or uuid.uuid4().hex, url=url, event=event,
            payload=payload, created_at=self._clock(),
            _secret=secret, _body=body, _headers=extra)
        self.log.append(delivery)
        return delivery

    def _delay_for(self, attempts_done: int) -> float:
        idx = min(attempts_done - 1, len(self.retry_schedule) - 1)
        return self.retry_schedule[idx] if self.retry_schedule else 0.0

    async def _attempt(self, delivery: Delivery) -> str:
        """One attempt.  Returns 'delivered' | 'retry' | 'dead'."""
        timestamp = int(self._clock())
        headers = {
            **delivery._headers,
            "content-type": "application/json",
            "x-darter-event": delivery.event,
            "x-darter-delivery": delivery.id,
            "x-darter-signature":
                f"t={timestamp},v1={sign(delivery._secret, delivery._body, timestamp)}",
        }
        delivery.attempts += 1
        self.metrics["attempted"] += 1
        status: int | None = None
        try:
            result = (self._sender(delivery.url, headers, delivery._body)
                      if self._sender is not None
                      else await asyncio.to_thread(
                          _urllib_send, delivery.url, headers,
                          delivery._body, self.timeout))
            if _is_awaitable(result):
                result = await cast(Awaitable[Any], result)
            status = int(result[0]) if isinstance(result, tuple) else int(
                getattr(result, "status_code", result))
        except Exception as exc:  # noqa: BLE001 - network boundary
            delivery.last_error = f"{type(exc).__name__}: {exc}"[:500]
        delivery.last_status = status
        if status is not None and 200 <= status < 300:
            delivery.status = "delivered"
            delivery.delivered_at = self._clock()
            delivery.next_attempt_at = None
            self.metrics["delivered"] += 1
            return "delivered"
        if status is not None:
            delivery.last_error = f"HTTP {status}"
        retryable = status is None or status in _RETRYABLE or status >= 500
        if retryable and delivery.attempts < self.max_attempts:
            return "retry"
        delivery.status = "dead"
        delivery.next_attempt_at = None
        self.dead_letters.append(delivery)
        self.metrics["dead"] += 1
        return "dead"


def _is_awaitable(value: Any) -> bool:
    return hasattr(value, "__await__")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kw: Any) -> None:
        return None


def _urllib_send(url: str, headers: dict[str, str], body: bytes,
                 timeout: float) -> int:
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(64 * 1024)  # bounded; body is discarded
            return int(response.status)
    except urllib.error.HTTPError as exc:
        exc.read(64 * 1024)
        return int(exc.code)
