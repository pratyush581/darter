"""Background tasks that run after the response.

Three ways in, FastAPI-familiar::

    from darter import BackgroundTasks, Response

    @app.post("/signup")
    async def signup(background: BackgroundTasks):
        background.add_task(send_welcome, email)   # sync or async
        return {"ok": True}

    @app.post("/other")
    async def other():
        return Response.json({"ok": True},
                             background=BackgroundTask(notify, 42))

    app.background(notify, 42)   # schedule right now (like app.spawn)

Semantics: tasks run sequentially in the order added, after the
response is produced — on the Python engine after the bytes are
written (for streams, after the stream is exhausted); on the Rust
engine once the response is handed to the core (it may overlap the
final socket flush). Sync callables run in a thread so they never
block the loop. A failing task is logged and the remaining tasks
still run. Tasks added via the injected ``BackgroundTasks`` run only
when the handler produces a response: if the handler raises (or times
out), they are dropped, matching Starlette/FastAPI. This is
in-process, per-worker, best-effort work — not a durable job queue;
a process exit can lose pending tasks.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

__all__ = ["BackgroundTask", "BackgroundTasks", "as_background_tasks"]


class BackgroundTask:
    """One callable (sync or async) with its arguments."""

    __slots__ = ("args", "func", "kwargs")

    def __init__(self, func: Callable[..., Any], *args: Any,
                 **kwargs: Any) -> None:
        if not callable(func) and not inspect.iscoroutine(func):
            raise TypeError(
                f"BackgroundTask needs a callable, got {type(func).__name__}")
        self.func = func
        self.args = args
        self.kwargs = kwargs

    async def run(self) -> None:
        if inspect.iscoroutine(self.func):
            await self.func
        elif inspect.iscoroutinefunction(self.func):
            await self.func(*self.args, **self.kwargs)
        else:
            # Sync work off the loop (Starlette threadpool behaviour).
            result = await asyncio.to_thread(
                self.func, *self.args, **self.kwargs)
            if inspect.isawaitable(result):
                await result


class BackgroundTasks:
    """Ordered collection; also the handler-parameter injection type."""

    def __init__(self, tasks: Any = None) -> None:
        self.tasks: list[BackgroundTask] = []
        for task in tasks or ():
            if isinstance(task, BackgroundTask):
                self.tasks.append(task)
            else:
                self.add(task)

    def add_task(self, func: Callable[..., Any], *args: Any,
                 **kwargs: Any) -> BackgroundTask:
        task = BackgroundTask(func, *args, **kwargs)
        self.tasks.append(task)
        return task

    def add(self, task: Any) -> None:
        """Add a BackgroundTask / callable / coroutine / collection."""
        normalized = as_background_tasks(task)
        if normalized is not None:
            self.tasks.extend(normalized.tasks)

    def __len__(self) -> int:
        return len(self.tasks)

    def __bool__(self) -> bool:
        return bool(self.tasks)

    async def run_all(self, logger: Any = None) -> None:
        for task in self.tasks:
            try:
                await task.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - task boundary
                if logger is not None:
                    logger.error(
                        "background_task_failed",
                        error=f"{type(exc).__name__}: {exc}")


def as_background_tasks(value: Any) -> BackgroundTasks | None:
    """Normalize background= values: BackgroundTasks | BackgroundTask |
    callable | coroutine | list/tuple of those | None."""
    if value is None:
        return None
    if isinstance(value, BackgroundTasks):
        return value
    if isinstance(value, BackgroundTask):
        return BackgroundTasks([value])
    if isinstance(value, (list, tuple)):
        tasks = BackgroundTasks()
        for item in value:
            tasks.add(item)
        return tasks
    if callable(value) or inspect.iscoroutine(value):
        return BackgroundTasks([BackgroundTask(value)])
    raise TypeError(
        "background must be a BackgroundTask, BackgroundTasks, "
        f"callable, or list of those; got {type(value).__name__}")
