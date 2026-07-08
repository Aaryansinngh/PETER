"""
PETER Background Task Runtime
==============================
Long-running, recurring, delayed, and supervised async jobs.

This is the persistence layer that makes PETER a runtime, not a REPL.

Task kinds
----------
  once      — run once, immediately or after a delay
  recurring — run every N seconds
  cron      — future: cron-expression scheduling

Supervision
-----------
Each task runs in its own asyncio.Task with:
  - crash isolation
  - configurable max_retries
  - exponential backoff on failure
  - event bus integration (TaskStarted / TaskFailed / TaskCompleted)

Usage
-----
    from peter.runtime.tasks import task_manager

    @task_manager.recurring(name="battery_check", interval=60)
    async def check_battery():
        ...

    task_id = await task_manager.submit_once(
        name="check_email_for_professor",
        coro=check_for_professor_email(),
        delay=0,
    )

    await task_manager.cancel(task_id)
    await task_manager.shutdown()
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Coroutine

logger = logging.getLogger("peter.runtime.tasks")


class TaskState(str, Enum):
    PENDING   = "pending"
    RUNNING   = "running"
    COMPLETED = "completed"
    FAILED    = "failed"
    CANCELLED = "cancelled"
    RETRYING  = "retrying"


@dataclass
class TaskRecord:
    task_id:     str
    name:        str
    kind:        str                    # "once" | "recurring"
    state:       TaskState = TaskState.PENDING
    created_at:  datetime  = field(default_factory=datetime.now)
    started_at:  datetime | None = None
    finished_at: datetime | None = None
    run_count:   int  = 0
    error_count: int  = 0
    last_error:  str | None = None
    interval:    float | None = None    # seconds, recurring only
    delay:       float = 0.0
    max_retries: int   = 3
    _asyncio_task: asyncio.Task | None = field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict:
        return {
            "task_id":    self.task_id,
            "name":       self.name,
            "kind":       self.kind,
            "state":      self.state.value,
            "run_count":  self.run_count,
            "error_count": self.error_count,
            "last_error": self.last_error,
            "interval":   self.interval,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }


CoroutineFactory = Callable[[], Coroutine[Any, Any, None]]


class TaskManager:
    """
    Manages the lifecycle of all background tasks in PETER.
    One instance lives for the runtime lifetime.
    Access via module-level `task_manager` singleton.
    """

    def __init__(self):
        self._tasks: dict[str, TaskRecord] = {}
        self._bus = None        # injected after bus init to avoid circular import

    def attach_bus(self, bus) -> None:
        self._bus = bus

    def _emit(self, event) -> None:
        if self._bus:
            self._bus.emit(event)

    # ── Submit API ────────────────────────────────────────────────────────────

    async def submit_once(
        self,
        name:        str,
        coro:        Coroutine,
        *,
        delay:       float = 0.0,
        max_retries: int   = 0,
    ) -> str:
        """Run a coroutine once, optionally after `delay` seconds."""
        task_id = uuid.uuid4().hex[:10]
        rec = TaskRecord(
            task_id=task_id, name=name, kind="once",
            delay=delay, max_retries=max_retries,
        )
        self._tasks[task_id] = rec
        rec._asyncio_task = asyncio.create_task(
            self._run_once(rec, coro), name=f"peter:{name}"
        )
        from peter.runtime.events import TaskScheduled
        self._emit(TaskScheduled(task_id=task_id, task_name=name, kind="once"))
        logger.info(f"Task submitted (once): {name} [{task_id}]")
        return task_id

    def recurring(
        self,
        name:        str,
        interval:    float,
        *,
        max_retries: int = 5,
        start_delay: float = 0.0,
    ) -> Callable[[CoroutineFactory], CoroutineFactory]:
        """
        Decorator. Registers a recurring task that calls the decorated
        async function every `interval` seconds.

        @task_manager.recurring(name="battery_check", interval=60)
        async def check_battery():
            ...
        """
        def decorator(fn: CoroutineFactory) -> CoroutineFactory:
            task_id = uuid.uuid4().hex[:10]
            rec = TaskRecord(
                task_id=task_id, name=name, kind="recurring",
                interval=interval, delay=start_delay, max_retries=max_retries,
            )
            self._tasks[task_id] = rec
            rec._asyncio_task = asyncio.ensure_future(
                self._run_recurring(rec, fn), 
            )
            from peter.runtime.events import TaskScheduled
            self._emit(TaskScheduled(task_id=task_id, task_name=name, kind="recurring"))
            logger.info(f"Task registered (recurring/{interval}s): {name} [{task_id}]")
            return fn
        return decorator

    async def submit_recurring(
        self,
        name:        str,
        factory:     CoroutineFactory,
        interval:    float,
        *,
        max_retries: int   = 5,
        start_delay: float = 0.0,
    ) -> str:
        """Programmatic recurring task submission."""
        task_id = uuid.uuid4().hex[:10]
        rec = TaskRecord(
            task_id=task_id, name=name, kind="recurring",
            interval=interval, delay=start_delay, max_retries=max_retries,
        )
        self._tasks[task_id] = rec
        rec._asyncio_task = asyncio.create_task(
            self._run_recurring(rec, factory), name=f"peter:{name}"
        )
        from peter.runtime.events import TaskScheduled
        self._emit(TaskScheduled(task_id=task_id, task_name=name, kind="recurring"))
        return task_id

    # ── Control ───────────────────────────────────────────────────────────────

    async def cancel(self, task_id: str) -> bool:
        rec = self._tasks.get(task_id)
        if not rec or not rec._asyncio_task:
            return False
        rec._asyncio_task.cancel()
        try:
            await rec._asyncio_task
        except asyncio.CancelledError:
            pass
        rec.state = TaskState.CANCELLED
        from peter.runtime.events import TaskCancelled
        self._emit(TaskCancelled(task_id=task_id, task_name=rec.name))
        logger.info(f"Task cancelled: {rec.name} [{task_id}]")
        return True

    async def shutdown(self) -> None:
        ids = list(self._tasks.keys())
        await asyncio.gather(*[self.cancel(tid) for tid in ids], return_exceptions=True)
        logger.info("TaskManager: all tasks cancelled")

    # ── Introspection ─────────────────────────────────────────────────────────

    def list_tasks(self) -> list[dict]:
        return [r.as_dict() for r in self._tasks.values()]

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self._tasks.get(task_id)

    def running_count(self) -> int:
        return sum(1 for r in self._tasks.values() if r.state == TaskState.RUNNING)

    # ── Runners ───────────────────────────────────────────────────────────────

    async def _run_once(self, rec: TaskRecord, coro: Coroutine) -> None:
        if rec.delay > 0:
            await asyncio.sleep(rec.delay)

        attempt = 0
        while True:
            rec.state      = TaskState.RUNNING
            rec.started_at = datetime.now()
            rec.run_count += 1

            from peter.runtime.events import TaskStarted, TaskCompleted, TaskFailed
            self._emit(TaskStarted(task_id=rec.task_id, task_name=rec.name))

            try:
                if attempt > 0:
                    # Re-create coro — can't reuse an exhausted one
                    logger.warning(f"Task {rec.name}: retry #{attempt}")
                await coro
                rec.state       = TaskState.COMPLETED
                rec.finished_at = datetime.now()
                self._emit(TaskCompleted(task_id=rec.task_id, task_name=rec.name))
                logger.info(f"Task completed: {rec.name}")
                return

            except asyncio.CancelledError:
                rec.state = TaskState.CANCELLED
                raise

            except Exception as e:
                rec.error_count += 1
                rec.last_error   = str(e)
                tb = traceback.format_exc()
                logger.error(f"Task failed: {rec.name} — {e}\n{tb}")
                self._emit(TaskFailed(task_id=rec.task_id, task_name=rec.name, error=str(e)))

                if attempt >= rec.max_retries:
                    rec.state = TaskState.FAILED
                    return

                attempt += 1
                rec.state = TaskState.RETRYING
                backoff = min(2 ** attempt, 60)
                await asyncio.sleep(backoff)

    async def _run_recurring(self, rec: TaskRecord, factory: CoroutineFactory) -> None:
        if rec.delay > 0:
            await asyncio.sleep(rec.delay)

        consecutive_failures = 0

        while True:
            rec.state      = TaskState.RUNNING
            rec.started_at = datetime.now()
            rec.run_count += 1

            from peter.runtime.events import TaskStarted, TaskCompleted, TaskFailed
            self._emit(TaskStarted(task_id=rec.task_id, task_name=rec.name))

            try:
                await factory()
                consecutive_failures = 0
                rec.state       = TaskState.RUNNING   # stays RUNNING between ticks
                rec.finished_at = datetime.now()
                self._emit(TaskCompleted(task_id=rec.task_id, task_name=rec.name))

            except asyncio.CancelledError:
                rec.state = TaskState.CANCELLED
                raise

            except Exception as e:
                consecutive_failures += 1
                rec.error_count += 1
                rec.last_error   = str(e)
                logger.error(f"Recurring task error: {rec.name} — {e}")
                self._emit(TaskFailed(task_id=rec.task_id, task_name=rec.name, error=str(e)))

                if consecutive_failures >= rec.max_retries:
                    logger.error(f"Task {rec.name} exceeded max_retries — stopping")
                    rec.state = TaskState.FAILED
                    return

                # Back off before next attempt
                backoff = min(2 ** consecutive_failures * 5, 300)
                await asyncio.sleep(backoff)
                continue

            await asyncio.sleep(rec.interval or 60)


# ── Singleton ─────────────────────────────────────────────────────────────────
task_manager = TaskManager()