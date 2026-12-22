"""The worker runner: SO_REUSEPORT workers with a supervisor.

- One worker process per slot; every worker binds the same port with
  SO_REUSEPORT (shared-nothing: the kernel load-balances accepts, no locks,
  a worker crash kills only its connections and clients resume from the
  session event log).
- The supervisor restarts crashed workers (with a small backoff).
- Graceful shutdown / deploys: SIGTERM makes a worker stop accepting, finish
  in-flight connections (bounded by the drain grace), and exit.
  `Supervisor.handover()` starts a new generation of workers first, then
  drains the old one, so connections are never dropped across a deploy.
"""

from __future__ import annotations

import multiprocessing
import os
import signal
import threading
import time
from typing import Any, Optional, Sequence

from .app import App

__all__ = ["Supervisor"]


def _worker_main(app: App, host: str, port: int, engine: str) -> None:
    # children should not inherit the parent's signal dispositions for INT
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app.run_single(host, port, engine=engine)


class _Worker:
    __slots__ = ("process", "generation")

    def __init__(self, process: Any, generation: int) -> None:
        self.process = process
        self.generation = generation


class Supervisor:
    """Forks and supervises N SO_REUSEPORT workers for one app.

    Only the fork start method is supported: workers inherit the app object
    (they are the same process image), which is the shared-nothing model the
    framework is built for. POSIX with SO_REUSEPORT only.
    """

    def __init__(self, app: App, host: str = "127.0.0.1", port: int = 8000,
                 workers: int = 0, *, engine: Optional[str] = None,
                 restart_backoff: float = 1.0, poll_interval: float = 0.1) -> None:
        if hasattr(os, "fork") is False:  # pragma: no cover
            raise RuntimeError("the worker supervisor needs a fork-capable OS")
        self.app = app
        self.host = host
        self.port = port
        self.size = workers or (os.cpu_count() or 1)
        self.engine = engine or ("rust" if app.has_rust_core() else "python")
        self.restart_backoff = restart_backoff
        self.poll_interval = poll_interval
        self.workers: list[Optional[_Worker]] = []
        self.generation = 0
        self.crashes: list[dict[str, Any]] = []
        self._ctx = multiprocessing.get_context("fork")
        self._stopping = False
        self._monitor: Optional[threading.Thread] = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Spawns the first generation and starts the supervisor thread."""
        self.workers = []
        for _ in range(self.size):
            self.workers.append(self._spawn(0))
        self.app.logger.info("supervisor_start", workers=self.size,
                             engine=self.engine, host=self.host, port=self.port)
        self._monitor = threading.Thread(target=self._monitor_loop,
                                         name="darter-supervisor", daemon=True)
        self._monitor.start()

    def _spawn(self, generation: int) -> _Worker:
        process = self._ctx.Process(
            target=_worker_main,
            args=(self.app, self.host, self.port, self.engine),
            daemon=True,
        )
        process.start()
        self.app.logger.info("worker_started", pid=process.pid, generation=generation)
        return _Worker(process, generation)

    def _monitor_loop(self) -> None:
        pending: list[tuple[int, float]] = []
        while not self._stopping:
            time.sleep(self.poll_interval)
            now = time.monotonic()
            for index, worker in enumerate(self.workers):
                if worker is None:
                    continue
                process = worker.process
                if process.exitcode is not None:
                    self.crashes.append({
                        "ts": time.time(),
                        "pid": process.pid,
                        "exitcode": process.exitcode,
                        "generation": worker.generation,
                    })
                    self.app.logger.error("worker_died", pid=process.pid,
                                          exitcode=process.exitcode)
                    self.workers[index] = None
                    pending.append((index, now + self.restart_backoff))
            still_pending: list[tuple[int, float]] = []
            for index, restart_at in pending:
                if restart_at <= now:
                    self.workers[index] = self._spawn(self.generation)
                else:
                    still_pending.append((index, restart_at))
            pending = still_pending

    # -- shutdown / handover -------------------------------------------------
    def stop(self, grace: float = 10.0) -> None:
        """SIGTERM every worker (drain: stop accepting, finish in-flight),
        then wait, then SIGKILL stragglers."""
        self._stopping = True
        alive = [w for w in self.workers if w is not None and w.process.exitcode is None]
        for worker in alive:
            worker.process.terminate()
        self._await_exit(alive, grace)
        self._monitor_join()
        self.app.logger.info("supervisor_stopped", workers=len(alive))

    def handover(self, count: Optional[int] = None, grace: float = 10.0,
                 settle: float = 0.3) -> None:
        """Zero-downtime deploy step: start successors sharing the port,
        then drain this generation. New connections go to the successors;
        in-flight connections on the old workers finish and exit."""
        count = count or self.size
        self.generation += 1
        successors: list[Optional[_Worker]] = []
        for _ in range(count):
            successors.append(self._spawn(self.generation))
        time.sleep(settle)  # let the successors bind the port
        old = self.workers
        self.workers = successors
        for worker in old:
            if worker is not None and worker.process.exitcode is None:
                worker.process.terminate()  # SIGTERM: drain and exit
        self._await_exit(old, grace)
        self.app.logger.info("handover_done", old_generation=self.generation - 1,
                             new_generation=self.generation)

    def run_forever(self) -> None:
        """Runs the supervisor in the foreground (the parent process).
        SIGTERM / SIGINT drain every worker and exit."""
        self.start()

        def on_signal(signum: int, frame: Any) -> None:
            self._stopping = True
            for worker in self.workers:
                if worker is not None and worker.process.exitcode is None:
                    worker.process.terminate()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        while not self._stopping:
            time.sleep(0.2)
        self.stop(grace=10.0)

    # -- helpers -----------------------------------------------------------
    def _await_exit(self, workers: Sequence[Optional[_Worker]], grace: float) -> None:
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if all(w is None or w.process.exitcode is not None for w in workers):
                return
            time.sleep(0.05)
        for worker in workers:
            if worker is not None and worker.process.exitcode is None:
                worker.process.kill()  # out of grace: hard stop
        for worker in workers:
            if worker is not None:
                worker.process.join(timeout=1.0)

    def _monitor_join(self) -> None:
        if self._monitor is not None:
            self._monitor.join(timeout=1.0)
            self._monitor = None

    def all_alive(self) -> int:
        """Number of live workers (used by tests and health checks)."""
        return sum(
            1 for w in self.workers
            if w is not None and w.process.exitcode is None
        )
