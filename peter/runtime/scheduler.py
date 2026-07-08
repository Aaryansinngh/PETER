"""
PETER Runtime Scheduler
========================
Higher-level scheduling on top of TaskManager.
Provides named, describable, persisted job schedules.

Schedules are persisted to ~/.peter/schedules.json
so they survive restarts.

Usage
-----
    from peter.runtime.scheduler import scheduler

    await scheduler.schedule(
        name        = "check_email_for_professor",
        description = "Notify me if professor emails",
        kind        = "recurring",
        interval    = 300,              # every 5 min
        action      = {"plugin": "gmail", "action": "search_emails",
                        "params": {"query": "from:professor"}},
        on_result   = my_async_callback,
    )

    await scheduler.cancel_by_name("check_email_for_professor")
    scheduler.list_schedules()
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from peter.runtime.tasks import task_manager

logger = logging.getLogger("peter.runtime.scheduler")
SCHEDULES_FILE = Path.home() / ".peter" / "schedules.json"

ResultCallback = Callable[[dict], Awaitable[None]]


@dataclass
class Schedule:
    name:        str
    description: str
    kind:        str                    # "once" | "recurring"
    action:      dict                   # {plugin, action, params}
    interval:    float | None = None    # seconds, recurring
    delay:       float        = 0.0
    enabled:     bool         = True
    created_at:  str          = field(default_factory=lambda: datetime.now().isoformat())
    task_id:     str | None   = None


class Scheduler:
    """
    Named, persisted job registry.
    Translates schedule definitions into TaskManager jobs.
    Registry survives across restarts via JSON persistence.
    """

    def __init__(self):
        self._schedules: dict[str, Schedule] = {}
        self._callbacks: dict[str, ResultCallback] = {}
        self._registry = None           # PluginRegistry, injected at boot

    def attach_registry(self, registry) -> None:
        self._registry = registry

    def _load(self) -> None:
        if not SCHEDULES_FILE.exists():
            return
        try:
            data = json.loads(SCHEDULES_FILE.read_text(encoding="utf-8"))
            for item in data:
                s = Schedule(**item)
                s.task_id = None        # task IDs don't survive restarts
                if s.enabled:
                    self._schedules[s.name] = s
            logger.info(f"Scheduler: loaded {len(self._schedules)} schedule(s)")
        except Exception as e:
            logger.error(f"Scheduler load failed: {e}")

    def _save(self) -> None:
        SCHEDULES_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = [asdict(s) for s in self._schedules.values()]
        SCHEDULES_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    async def start(self) -> None:
        """Called at runtime boot — restores persisted schedules."""
        self._load()
        for s in list(self._schedules.values()):
            if s.enabled:
                await self._spawn(s)

    async def schedule(
        self,
        name:        str,
        description: str,
        kind:        str,
        action:      dict,
        *,
        interval:    float | None  = None,
        delay:       float         = 0.0,
        on_result:   ResultCallback | None = None,
        persist:     bool          = True,
    ) -> str:
        """
        Register and start a schedule.
        Returns task_id.
        """
        if name in self._schedules:
            await self.cancel_by_name(name)

        s = Schedule(
            name=name, description=description, kind=kind,
            action=action, interval=interval, delay=delay,
        )
        self._schedules[name] = s
        if on_result:
            self._callbacks[name] = on_result
        if persist:
            self._save()

        await self._spawn(s)
        logger.info(f"Scheduler: registered '{name}' ({kind})")
        return s.task_id or ""

    async def cancel_by_name(self, name: str) -> bool:
        s = self._schedules.get(name)
        if not s:
            return False
        if s.task_id:
            await task_manager.cancel(s.task_id)
        s.enabled = False
        self._save()
        del self._schedules[name]
        logger.info(f"Scheduler: cancelled '{name}'")
        return True

    def list_schedules(self) -> list[dict]:
        out = []
        for s in self._schedules.values():
            d = asdict(s)
            task = task_manager.get_task(s.task_id or "")
            d["task_state"] = task.state.value if task else "unknown"
            out.append(d)
        return out

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _spawn(self, s: Schedule) -> None:
        action = s.action

        async def _run_action():
            if not self._registry:
                logger.warning("Scheduler: no registry attached — cannot execute action")
                return
            result = await self._registry.execute(
                action["plugin"], action["action"], action.get("params", {})
            )
            cb = self._callbacks.get(s.name)
            if cb:
                await cb({"success": result.success, "data": result.data, "error": result.error})
            if not result.success:
                raise RuntimeError(result.error or "action failed")

        if s.kind == "recurring" and s.interval:
            task_id = await task_manager.submit_recurring(
                name=s.name, factory=_run_action,
                interval=s.interval, start_delay=s.delay,
            )
        else:
            task_id = await task_manager.submit_once(
                name=s.name, coro=_run_action(), delay=s.delay,
            )

        s.task_id = task_id


# ── Singleton ─────────────────────────────────────────────────────────────────
scheduler = Scheduler()