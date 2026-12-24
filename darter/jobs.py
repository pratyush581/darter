"""Durable background jobs on SQLite — work that survives restarts.

``darter.background`` runs a task after the response, in-process: a
deploy or crash loses it.  This module is the durable counterpart:
jobs are rows in a SQLite table (WAL mode), claimed by one or more
worker processes with a lease, retried with backoff + jitter, and
parked in a dead-letter state when attempts run out.

Beginner shape::

    from darter.jobs import JobQueue, JobWorker

    queue = JobQueue("jobs.db")                  # file = survives restarts
    queue.enqueue("send_email", {"to": "a@b.c"},
                  idempotency_key="welcome:user-42")

    worker = JobWorker(queue)

    @worker.handler("send_email")
    async def send_email(payload):
        ...

    await worker.run_forever()                   # or worker.run_once()

Semantics, honestly:

* **At-least-once.**  If a worker dies mid-job, its lease expires and
  another worker re-runs the job.  Handlers must be idempotent (or
  dedupe on ``job.idempotency_key`` / a business key in the payload).
* **Multi-worker safe on one host/filesystem.**  Claims run under
  ``BEGIN IMMEDIATE`` so two processes never claim the same row.
  SQLite over NFS / across hosts is *not* safe — that is when you
  move the same interface to Postgres (see :class:`JobStore`).
* **ECS fit:** run the worker as a second container in the same task
  (sidecar sharing an EFS volume for the DB file), or in-process via
  ``asyncio.create_task(worker.run_forever())`` next to the web app
  for small deployments.  One task = one SQLite writer set; scale
  workers within the task/host before reaching for Postgres.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import random
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = ["Job", "JobQueue", "JobStore", "JobWorker", "backoff_delay"]

_MAX_PAYLOAD_BYTES = 256 * 1024
_MAX_NAME = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS darter_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 0,
    run_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    idempotency_key TEXT UNIQUE,
    leased_by TEXT,
    lease_until REAL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS darter_jobs_claim
    ON darter_jobs (status, run_at, priority DESC, created_at);
"""


def backoff_delay(attempt: int, *, base: float = 1.0, maximum: float = 300.0,
                  jitter: bool = True,
                  rand: Callable[[], float] = random.random) -> float:
    """Delay before retry number ``attempt`` (1-based): ``base * 2**n``
    capped at ``maximum``, with full jitter (uniform in ``[0, delay]``)
    so a fleet of workers does not retry in lockstep."""
    delay = min(maximum, base * (2 ** max(0, attempt - 1)))
    return delay * rand() if jitter else delay


@dataclass
class Job:
    id: str
    name: str
    payload: Any
    status: str                 # pending | running | done | dead
    priority: int = 0
    attempts: int = 0
    max_attempts: int = 3
    idempotency_key: str | None = None
    leased_by: str | None = None
    lease_until: float | None = None
    run_at: float = 0.0
    last_error: str | None = None
    created_at: float = 0.0
    completed_at: float | None = None


@runtime_checkable
class JobStore(Protocol):
    """The store interface a Postgres implementation would satisfy.

    SQLite (:class:`JobQueue`) is the shipped implementation.  A
    Postgres store keeps the same methods; only ``claim`` changes —
    it becomes one statement using ``FOR UPDATE SKIP LOCKED``::

        UPDATE darter_jobs SET status='running', attempts=attempts+1,
               leased_by=$1, lease_until=now()+$2
        WHERE id = (SELECT id FROM darter_jobs
                    WHERE (status='pending' AND run_at <= now())
                       OR (status='running' AND lease_until <= now())
                    ORDER BY priority DESC, run_at, created_at
                    FOR UPDATE SKIP LOCKED LIMIT 1)
        RETURNING *

    Everything above the store (worker, retries, DLQ, metrics) is
    unchanged, which is the point of the protocol.
    """

    def enqueue(self, name: str, payload: Any = None, **kw: Any) -> str: ...
    def claim(self, worker_id: str) -> Job | None: ...
    def complete(self, job_id: str, worker_id: str | None = None) -> bool: ...
    def fail(self, job_id: str, error: str,
             worker_id: str | None = None) -> str | None: ...
    def metrics(self) -> dict[str, Any]: ...


class JobQueue:
    """SQLite-backed durable queue.  ``path=":memory:"`` for tests
    (single instance only); a file path for anything real.

    ``lease_seconds`` is the visibility timeout: a claimed job is
    invisible to other workers until the lease expires (worker death)
    or it completes/fails.  Long handlers get lease heartbeats from
    :class:`JobWorker`; size the lease above your p99 job time anyway.
    """

    def __init__(self, path: str = ":memory:", *,
                 lease_seconds: float = 30.0,
                 backoff_base: float = 1.0, backoff_max: float = 300.0,
                 jitter: bool = True,
                 clock: Callable[[], float] = time.time,
                 rand: Callable[[], float] = random.random) -> None:
        self.path = path
        self.lease_seconds = float(lease_seconds)
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._jitter = jitter
        self._clock = clock
        self._rand = rand
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False,
                                     isolation_level=None, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=10000")
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)

    # -- producer -----------------------------------------------------
    def enqueue(self, name: str, payload: Any = None, *,
                delay: float = 0.0, run_at: float | None = None,
                priority: int = 0, max_attempts: int = 3,
                idempotency_key: str | None = None) -> str:
        """Add a job; returns its id.

        Higher ``priority`` runs first (then earliest ``run_at``).
        With ``idempotency_key``, re-enqueueing the same key returns
        the *existing* job's id and adds nothing — safe to call from a
        retried request handler.  The key is remembered while the row
        exists; :meth:`purge` eventually forgets finished keys.
        """
        if not name or len(name) > _MAX_NAME:
            raise ValueError(f"job name must be 1..{_MAX_NAME} chars")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if delay < 0:
            raise ValueError("delay must be >= 0")
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        if len(body.encode()) > _MAX_PAYLOAD_BYTES:
            raise ValueError(
                f"payload exceeds {_MAX_PAYLOAD_BYTES} bytes; store the "
                "blob in darter.storage and enqueue its key instead")
        now = self._clock()
        job_id = uuid.uuid4().hex
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO darter_jobs (id, name, payload, priority,"
                    " run_at, max_attempts, idempotency_key, created_at,"
                    " updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (job_id, name, body, int(priority),
                     run_at if run_at is not None else now + delay,
                     int(max_attempts), idempotency_key, now, now))
            except sqlite3.IntegrityError:
                if idempotency_key is None:
                    raise
                row = self._conn.execute(
                    "SELECT id FROM darter_jobs WHERE idempotency_key=?",
                    (idempotency_key,)).fetchone()
                if row is None:  # pragma: no cover - raced purge
                    raise
                return str(row["id"])
        return job_id

    # -- worker side --------------------------------------------------
    def claim(self, worker_id: str | None = None, *,
              lease_seconds: float | None = None) -> Job | None:
        """Atomically claim the next due job, or ``None``.

        ``BEGIN IMMEDIATE`` takes the write lock before selecting, so
        concurrent workers (threads or processes on this host) can
        never claim the same row.  Expired leases are reclaimable;
        an expired job that already used its attempts goes dead.
        """
        worker_id = worker_id or f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        now = self._clock()
        lease_until = now + (lease_seconds or self.lease_seconds)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                cur.execute(
                    "UPDATE darter_jobs SET status='dead', leased_by=NULL,"
                    " lease_until=NULL, last_error=COALESCE(last_error,"
                    " 'lease expired on final attempt'), updated_at=?"
                    " WHERE status='running' AND lease_until<=?"
                    " AND attempts>=max_attempts", (now, now))
                row = cur.execute(
                    "SELECT * FROM darter_jobs WHERE"
                    " (status='pending' AND run_at<=?)"
                    " OR (status='running' AND lease_until<=?)"
                    " ORDER BY priority DESC, run_at ASC, created_at ASC"
                    " LIMIT 1", (now, now)).fetchone()
                if row is None:
                    cur.execute("COMMIT")
                    return None
                cur.execute(
                    "UPDATE darter_jobs SET status='running',"
                    " attempts=attempts+1, leased_by=?, lease_until=?,"
                    " updated_at=? WHERE id=?",
                    (worker_id, lease_until, now, row["id"]))
                claimed = cur.execute(
                    "SELECT * FROM darter_jobs WHERE id=?",
                    (row["id"],)).fetchone()
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
        return _to_job(claimed)

    def complete(self, job_id: str, worker_id: str | None = None) -> bool:
        """Mark done.  With ``worker_id``, only the lease holder can —
        a zombie worker whose lease was reclaimed cannot complete a
        job another worker now owns.  Returns whether it applied."""
        now = self._clock()
        sql = ("UPDATE darter_jobs SET status='done', completed_at=?,"
               " leased_by=NULL, lease_until=NULL, updated_at=?"
               " WHERE id=? AND status='running'")
        args: list[Any] = [now, now, job_id]
        if worker_id is not None:
            sql += " AND leased_by=?"
            args.append(worker_id)
        with self._lock:
            return self._conn.execute(sql, args).rowcount == 1

    def fail(self, job_id: str, error: str,
             worker_id: str | None = None) -> str | None:
        """Record a failure: reschedule with backoff, or dead-letter
        when attempts are exhausted.  Returns the new status
        (``"pending"``/``"dead"``) or ``None`` if not yours to fail."""
        now = self._clock()
        with self._lock:
            # BEGIN IMMEDIATE: the read-check-update must be atomic, or
            # a zombie worker could fail a job already reclaimed by
            # another worker between the check and the update.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                return self._fail_locked(job_id, error, worker_id, now)
            finally:
                self._conn.execute("COMMIT")

    def _fail_locked(self, job_id: str, error: str,
                     worker_id: str | None,
                     now: float) -> str | None:
        row = self._conn.execute(
            "SELECT attempts, max_attempts, leased_by, status"
            " FROM darter_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "running":
            return None
        if worker_id is not None and row["leased_by"] != worker_id:
            return None
        if row["attempts"] >= row["max_attempts"]:
            self._conn.execute(
                "UPDATE darter_jobs SET status='dead', last_error=?,"
                " leased_by=NULL, lease_until=NULL, updated_at=?"
                " WHERE id=?", (str(error)[:2000], now, job_id))
            return "dead"
        delay = backoff_delay(row["attempts"], base=self._backoff_base,
                              maximum=self._backoff_max,
                              jitter=self._jitter, rand=self._rand)
        self._conn.execute(
            "UPDATE darter_jobs SET status='pending', run_at=?,"
            " last_error=?, leased_by=NULL, lease_until=NULL,"
            " updated_at=? WHERE id=?",
            (now + delay, str(error)[:2000], now, job_id))
        return "pending"

    def extend_lease(self, job_id: str, worker_id: str,
                     seconds: float | None = None) -> bool:
        """Heartbeat: push the lease out (long-running handlers)."""
        with self._lock:
            return self._conn.execute(
                "UPDATE darter_jobs SET lease_until=?, updated_at=?"
                " WHERE id=? AND status='running' AND leased_by=?",
                (self._clock() + (seconds or self.lease_seconds),
                 self._clock(), job_id, worker_id)).rowcount == 1

    # -- inspection / housekeeping ------------------------------------
    def get(self, job_id: str) -> Job | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM darter_jobs WHERE id=?", (job_id,)).fetchone()
        return _to_job(row) if row else None

    def dead_letters(self, *, limit: int = 100) -> list[Job]:
        """Dead-letter queue, newest first (bounded ``limit``)."""
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM darter_jobs WHERE status='dead'"
                " ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [_to_job(r) for r in rows]

    def requeue_dead(self, job_id: str) -> bool:
        """Move a dead job back to pending with a fresh attempt budget
        (after you fix the bug that killed it)."""
        now = self._clock()
        with self._lock:
            return self._conn.execute(
                "UPDATE darter_jobs SET status='pending', attempts=0,"
                " run_at=?, last_error=NULL, updated_at=?"
                " WHERE id=? AND status='dead'",
                (now, now, job_id)).rowcount == 1

    def purge(self, *, done_older_than: float = 7 * 86400,
              dead_older_than: float | None = None) -> int:
        """Delete old finished rows (bounds table + idempotency-key
        growth).  Returns rows deleted.  Schedule it daily."""
        now = self._clock()
        deleted = 0
        with self._lock:
            deleted += self._conn.execute(
                "DELETE FROM darter_jobs WHERE status='done'"
                " AND completed_at<?", (now - done_older_than,)).rowcount
            if dead_older_than is not None:
                deleted += self._conn.execute(
                    "DELETE FROM darter_jobs WHERE status='dead'"
                    " AND updated_at<?", (now - dead_older_than,)).rowcount
        return deleted

    def metrics(self) -> dict[str, Any]:
        """Counts by status + oldest pending age — scrape/log this."""
        now = self._clock()
        with self._lock:
            counts = dict(self._conn.execute(
                "SELECT status, COUNT(*) FROM darter_jobs"
                " GROUP BY status").fetchall())
            oldest = self._conn.execute(
                "SELECT MIN(created_at) FROM darter_jobs"
                " WHERE status='pending' AND run_at<=?", (now,)).fetchone()[0]
            scheduled = self._conn.execute(
                "SELECT COUNT(*) FROM darter_jobs WHERE status='pending'"
                " AND run_at>?", (now,)).fetchone()[0]
        return {
            "pending": counts.get("pending", 0),
            "running": counts.get("running", 0),
            "done": counts.get("done", 0),
            "dead": counts.get("dead", 0),
            "scheduled": scheduled,
            "oldest_pending_age_seconds":
                round(now - oldest, 3) if oldest is not None else None,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> JobQueue:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _to_job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"], name=row["name"], payload=json.loads(row["payload"]),
        status=row["status"], priority=row["priority"],
        attempts=row["attempts"], max_attempts=row["max_attempts"],
        idempotency_key=row["idempotency_key"], leased_by=row["leased_by"],
        lease_until=row["lease_until"], run_at=row["run_at"],
        last_error=row["last_error"], created_at=row["created_at"],
        completed_at=row["completed_at"])


class JobWorker:
    """Runs handlers for claimed jobs.  Handlers are sync or async
    callables taking ``(payload)`` or ``(payload, job)``.

    ``concurrency`` claim-loops share this worker id.  ``stop()`` is
    graceful: no new claims, in-flight handlers finish (bounded by
    ``stop(timeout=...)``, after which they are cancelled and their
    leases simply expire for another worker).
    """

    def __init__(self, queue: JobQueue, handlers: dict[str, Callable] | None = None,
                 *, concurrency: int = 4, poll_interval: float = 0.25,
                 worker_id: str | None = None, heartbeat: bool = True) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.queue = queue
        self.handlers: dict[str, Callable] = dict(handlers or {})
        self.concurrency = concurrency
        self.poll_interval = poll_interval
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.heartbeat = heartbeat
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.metrics: dict[str, int] = {"claimed": 0, "completed": 0,
                                        "failed": 0, "dead": 0}

    def handler(self, name: str) -> Callable:
        def register(func: Callable) -> Callable:
            self.handlers[name] = func
            return func
        return register

    async def run_once(self) -> bool:
        """Claim and run one job.  ``False`` when nothing was due.
        Handy in tests and cron-style invocations."""
        job = await asyncio.to_thread(self.queue.claim, self.worker_id)
        if job is None:
            return False
        self.metrics["claimed"] += 1
        await self._execute(job)
        return True

    async def _execute(self, job: Job) -> None:
        func = self.handlers.get(job.name)
        beat: asyncio.Task | None = None
        if self.heartbeat:
            beat = asyncio.create_task(self._heartbeat(job.id))
        try:
            if func is None:
                raise LookupError(f"no handler registered for job {job.name!r}")
            args = (job.payload, job) if _wants_job(func) else (job.payload,)
            if inspect.iscoroutinefunction(func):
                await func(*args)
            else:  # sync handler: keep it off the event loop
                result = await asyncio.to_thread(func, *args)
                if inspect.isawaitable(result):
                    await result
        except asyncio.CancelledError:
            raise  # lease expiry hands it to another worker
        except Exception as exc:  # noqa: BLE001 - job boundary
            status = await asyncio.to_thread(
                self.queue.fail, job.id,
                f"{type(exc).__name__}: {exc}", self.worker_id)
            self.metrics["failed"] += 1
            if status == "dead":
                self.metrics["dead"] += 1
        else:
            if await asyncio.to_thread(
                    self.queue.complete, job.id, self.worker_id):
                self.metrics["completed"] += 1
        finally:
            if beat is not None:
                beat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await beat

    async def _heartbeat(self, job_id: str) -> None:
        interval = max(0.05, self.queue.lease_seconds / 3)
        while True:
            await asyncio.sleep(interval)
            await asyncio.to_thread(
                self.queue.extend_lease, job_id, self.worker_id)

    async def run_forever(self) -> None:
        """Claim-loop until :meth:`stop`.  Run as its own process /
        ECS sidecar, or as a task beside the web app."""
        self._stop.clear()
        self._tasks = [asyncio.create_task(self._loop())
                       for _ in range(self.concurrency)]
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            if not self._stop.is_set():
                raise
        finally:
            self._tasks = []

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ran = await self.run_once()
            except Exception:  # noqa: BLE001 - keep the loop alive
                ran = False
            if not ran:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(),
                                           self.poll_interval)

    async def stop(self, *, timeout: float = 30.0) -> None:
        """Graceful stop: finish in-flight jobs, claim no new ones."""
        self._stop.set()
        if not self._tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*self._tasks, return_exceptions=True), timeout)
        except (TimeoutError, asyncio.TimeoutError):
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)


def _wants_job(func: Callable) -> bool:
    try:
        params = [p for p in inspect.signature(func).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2
