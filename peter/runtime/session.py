"""
PETER Session Context Engine
==============================
Unified session state that auto-updates from runtime events.
Replaces the primitive SessionContext in memory.py.

Tracks
------
- Active apps (open/close)
- Active browser tabs
- Current project context
- Workflow stack
- Execution history (last 50 plans)
- Recent failures
- Active background tasks

Event-driven
------------
Session state is updated automatically by subscribing to the event bus.
No manual update calls needed — the runtime drives it.

Usage
-----
    from peter.runtime.session import session

    session.attach_bus(bus)
    session.current_project   # → "ML Assignment" | None
    session.active_apps       # → {"chrome", "vscode"}
    session.context_snapshot()  # → dict for prompt injection
"""
from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("peter.runtime.session")
SESSION_FILE = Path.home() / ".peter" / "session_snapshot.json"


@dataclass
class PlanSummary:
    plan_id:   str
    summary:   str
    success:   bool
    ts:        str = field(default_factory=lambda: datetime.now().isoformat())
    duration_ms: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class TabSummary:
    tab_id: str
    url:    str
    title:  str


class SessionEngine:
    """
    Reactive session state engine.
    Subscribes to event bus to maintain live state automatically.
    """

    def __init__(self):
        self.started_at:      datetime       = datetime.now()
        self.active_apps:     set[str]       = set()
        self.active_tabs:     list[TabSummary] = []
        self.current_project: str | None     = None
        self.workflow_stack:  list[str]      = []
        self.recent_plans:    deque[PlanSummary] = deque(maxlen=50)
        self.recent_failures: deque[dict]    = deque(maxlen=20)
        self.active_task_ids: set[str]       = set()
        self._bus = None

    def attach_bus(self, bus) -> None:
        """Wire up event subscriptions. Call once at boot."""
        self._bus = bus
        self._register_listeners(bus)

    def _register_listeners(self, bus) -> None:
        from peter.runtime.events import (
            StepCompleted, StepFailed, PlanCompleted,
            WorkflowStarted, WorkflowCompleted,
            BrowserTabChanged, BrowserDisconnected,
            TaskScheduled, TaskCancelled, TaskCompleted, TaskFailed,
            SessionShutdown,
        )

        @bus.on(StepCompleted)
        async def _on_step_ok(evt: StepCompleted):
            if evt.plugin == "apps" and evt.action == "open":
                name = evt.result.get("app", "")
                if name:
                    self.active_apps.add(name.lower())
            elif evt.plugin == "apps" and evt.action == "close":
                # result doesn't have app name easily — we infer from metadata
                pass

        @bus.on(StepFailed)
        async def _on_step_fail(evt: StepFailed):
            self.recent_failures.append({
                "ts":     datetime.now().isoformat(),
                "plugin": evt.plugin,
                "action": evt.action,
                "error":  evt.error,
            })

        @bus.on(PlanCompleted)
        async def _on_plan_done(evt: PlanCompleted):
            self.recent_plans.append(PlanSummary(
                plan_id=evt.plan_id,
                summary="",        # enriched by router
                success=evt.fail == 0,
                duration_ms=evt.duration_ms,
            ))
            self._maybe_save_snapshot()

        @bus.on(WorkflowStarted)
        async def _on_wf_start(evt: WorkflowStarted):
            self.workflow_stack.append(evt.workflow_name)

        @bus.on(WorkflowCompleted)
        async def _on_wf_done(evt: WorkflowCompleted):
            if evt.workflow_name in self.workflow_stack:
                self.workflow_stack.remove(evt.workflow_name)

        @bus.on(BrowserTabChanged)
        async def _on_tab_change(evt: BrowserTabChanged):
            self.active_tabs = [
                t for t in self.active_tabs if t.tab_id != evt.tab_id
            ]
            self.active_tabs.insert(0, TabSummary(evt.tab_id, evt.url, evt.title))
            self.active_tabs = self.active_tabs[:10]   # cap

            # Infer project from tab title
            self._infer_project_from_tab(evt.title, evt.url)

        @bus.on(BrowserDisconnected)
        async def _on_browser_dc(_):
            self.active_tabs = []

        @bus.on(TaskScheduled)
        async def _on_task_sched(evt):
            self.active_task_ids.add(evt.task_id)

        @bus.on(TaskCancelled)
        async def _on_task_cancel(evt):
            self.active_task_ids.discard(evt.task_id)

        @bus.on(TaskCompleted)
        async def _on_task_done(evt):
            self.active_task_ids.discard(evt.task_id)

        @bus.on(TaskFailed)
        async def _on_task_fail(evt):
            self.active_task_ids.discard(evt.task_id)

        @bus.on(SessionShutdown)
        async def _on_shutdown(_):
            self._save_snapshot()

    # ── Project inference ─────────────────────────────────────────────────────

    def _infer_project_from_tab(self, title: str, url: str) -> None:
        """
        Heuristic: infer current project from active browser tab.
        Extendable with user-defined project → URL mappings.
        """
        indicators = {
            "github.com": lambda t: t.split("/")[4] if t.count("/") >= 4 else None,
            "notion.so":  lambda t: title.split(" - ")[0] if " - " in title else None,
            "localhost":  lambda _: title,
        }
        for domain, extractor in indicators.items():
            if domain in url:
                proj = extractor(url)
                if proj:
                    self.current_project = proj[:60]
                    return

    # ── Context for prompt injection ──────────────────────────────────────────

    def context_snapshot(self) -> dict:
        """Returns a compact dict injected into the AI system prompt."""
        return {
            "active_apps":     sorted(self.active_apps),
            "active_tabs":     [{"title": t.title, "url": t.url} for t in self.active_tabs[:3]],
            "current_project": self.current_project,
            "workflow_stack":  self.workflow_stack,
            "recent_actions":  [p.as_dict() for p in list(self.recent_plans)[-5:]],
            "recent_failures": list(self.recent_failures)[-3:],
            "active_tasks":    len(self.active_task_ids),
            "session_age_min": int((datetime.now() - self.started_at).total_seconds() / 60),
        }

    def context_for_prompt(self) -> str:
        """Short text string injected into AI prompts."""
        parts = []
        if self.active_apps:
            parts.append(f"Open apps: {', '.join(sorted(self.active_apps))}")
        if self.current_project:
            parts.append(f"Current project: {self.current_project}")
        if self.active_tabs:
            tab = self.active_tabs[0]
            parts.append(f"Active tab: {tab.title[:50]}")
        if self.workflow_stack:
            parts.append(f"Active workflow: {self.workflow_stack[-1]}")
        if self.recent_plans:
            last = list(self.recent_plans)[-1]
            parts.append(f"Last action: {last.summary}")
        return "\n".join(parts)

    # ── Snapshot persistence ──────────────────────────────────────────────────

    def _maybe_save_snapshot(self) -> None:
        if len(self.recent_plans) % 10 == 0:
            self._save_snapshot()

    def _save_snapshot(self) -> None:
        try:
            data = {
                "saved_at":       datetime.now().isoformat(),
                "active_apps":    list(self.active_apps),
                "current_project": self.current_project,
                "recent_plans":   [p.as_dict() for p in list(self.recent_plans)[-10:]],
            }
            SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
            SESSION_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            logger.error(f"Session snapshot save failed: {e}")

    def load_snapshot(self) -> None:
        if not SESSION_FILE.exists():
            return
        try:
            data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            for a in data.get("active_apps", []):
                self.active_apps.add(a)
            self.current_project = data.get("current_project")
            logger.info(f"Session: restored snapshot from {data.get('saved_at', '?')}")
        except Exception as e:
            logger.error(f"Session snapshot load failed: {e}")


# ── Singleton ─────────────────────────────────────────────────────────────────
session = SessionEngine()