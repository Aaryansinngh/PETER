"""
PETER FastAPI Server — v2
==========================
Exposes PETER as a local HTTP + WebSocket service.
Runs on localhost:7799 only — never exposed externally.

Endpoints:
  POST /execute            — natural language → ActionPlan + result
  WS   /stream             — stream execution status as steps complete
  GET  /status             — current session context
  GET  /plugins            — list loaded plugins + schemas
  GET  /history            — recent audit log entries
  POST /memory/search      — search audit log
  GET  /memory/what        — "what was I doing yesterday"
  GET  /runtime/status     — event bus, tasks, browser, tracer, session
  GET  /runtime/traces     — recent execution traces
  GET  /runtime/tasks      — background task list
  GET  /runtime/bus        — event bus metrics + recent events
  POST /runtime/schedule   — register a recurring/once job
  DELETE /runtime/schedule/{name} — cancel a named job

Run:
    python -m peter.server
"""
from __future__ import annotations

# ── UTF-8 fix ─────────────────────────────────────────────────────────────────
import io
import sys
if sys.platform == "win32":
    for _s in ("stdout", "stderr"):
        _stream = getattr(sys, _s)
        if hasattr(_stream, "buffer"):
            setattr(sys, _s, io.TextIOWrapper(
                _stream.buffer, encoding="utf-8", errors="replace", line_buffering=True
            ))

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# ── Runtime singletons ────────────────────────────────────────────────────────
from peter.runtime.event_bus import bus
from peter.runtime.events import SessionStarted, SessionShutdown
from peter.runtime.tasks import task_manager
from peter.runtime.scheduler import scheduler
from peter.runtime.browser_session import browser_session
from peter.runtime.session import session
from peter.runtime.tracing import tracer

# ── Core ──────────────────────────────────────────────────────────────────────
from peter.core.memory import MemoryManager
from peter.core.schema import ActionPlan, ExecutionStatus, PlanResult
from peter.executor.audit import AuditLogger
from peter.executor.router import ActionRouter
from peter.intent.engine import IntentEngine

# ── Plugins ───────────────────────────────────────────────────────────────────
from peter.plugins.apps import AppsPlugin
from peter.plugins.base import registry
from peter.plugins.browser import BrowserPlugin
from peter.plugins.contacts import ContactsPlugin
from peter.plugins.files import FilesPlugin
from peter.plugins.gmail import GmailPlugin
from peter.plugins.spotify import SpotifyPlugin
from peter.plugins.watchers import WatchersPlugin
from peter.plugins.workflows import WorkflowsPlugin

logger = logging.getLogger("peter.server")

_LOG_DIR = Path.home() / ".peter" / "logs"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[
        logging.FileHandler(_LOG_DIR / "peter.log", encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)
logging.getLogger("peter").setLevel(logging.INFO)


# ── Request / Response models ─────────────────────────────────────────────────

class ExecuteRequest(BaseModel):
    input:        str
    confirm_all:  bool = False

class ExecuteResponse(BaseModel):
    plan_id:      str
    summary:      str
    confidence:   float
    risk:         str
    status:       str
    steps_ok:     int
    steps_fail:   int
    duration_ms:  int
    error:        str | None
    step_details: list[dict]

class MemorySearchRequest(BaseModel):
    query:      str | None = None
    event_type: str | None = None
    since_iso:  str | None = None
    until_iso:  str | None = None
    limit:      int        = 20

class ScheduleRequest(BaseModel):
    name:        str
    description: str
    kind:        str        = "recurring"   # "once" | "recurring"
    plugin:      str
    action:      str
    params:      dict       = {}
    interval:    float | None = None        # seconds, required for recurring
    delay:       float      = 0.0
    persist:     bool       = True


# ── Registry builder ──────────────────────────────────────────────────────────

def _build_registry():
    watcher = WatchersPlugin()
    watcher.attach_bus(bus)

    registry.register(AppsPlugin())
    registry.register(FilesPlugin())
    registry.register(WorkflowsPlugin())
    registry.register(ContactsPlugin())
    registry.register(BrowserPlugin())
    registry.register(SpotifyPlugin())
    registry.register(GmailPlugin())
    registry.register(watcher)
    return registry


# ── App factory ───────────────────────────────────────────────────────────────

def build_app() -> FastAPI:
    reg    = _build_registry()
    memory = MemoryManager()
    audit  = AuditLogger()
    engine = IntentEngine(reg)

    async def _auto_confirm(plan: ActionPlan, _) -> bool:
        return True

    router = ActionRouter(reg, audit, _auto_confirm)

    app = FastAPI(
        title="PETER",
        description="Personal Execution and Task Engine Runtime — local API",
        version="0.4.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost", "http://127.0.0.1",
                       "chrome-extension://*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Startup / Shutdown ────────────────────────────────────────────────────

    @app.on_event("startup")
    async def on_startup():
        # Attach bus to all runtime singletons
        task_manager.attach_bus(bus)
        browser_session.attach_bus(bus)
        session.attach_bus(bus)

        # Scheduler needs registry to execute scheduled plugin actions
        scheduler.attach_registry(reg)

        # Restore session state from last run
        session.load_snapshot()

        # Start browser heartbeat (background loop)
        await browser_session.start()

        # Restore persisted schedules from ~/.peter/schedules.json
        await scheduler.start()

        bus.emit(SessionStarted())
        logger.info("PETER server runtime booted.")

    @app.on_event("shutdown")
    async def on_shutdown():
        bus.emit(SessionShutdown())
        await task_manager.shutdown()
        await browser_session.stop()
        await reg.shutdown()
        memory.shutdown()
        logger.info("PETER server shutdown complete.")

    # ── /execute ─────────────────────────────────────────────────────────────

    @app.post("/execute", response_model=ExecuteResponse)
    async def execute(req: ExecuteRequest):
        plan = await engine.parse(req.input)

        if plan.is_ambiguous or plan.is_empty():
            return ExecuteResponse(
                plan_id=plan.id,
                summary=plan.clarification_needed or "Nothing to do.",
                confidence=plan.confidence, risk=plan.estimated_risk.value,
                status="skipped", steps_ok=0, steps_fail=0,
                duration_ms=0, error=None, step_details=[],
            )

        if plan.requires_confirmation and not req.confirm_all:
            return ExecuteResponse(
                plan_id=plan.id, summary=plan.intent_summary,
                confidence=plan.confidence, risk=plan.estimated_risk.value,
                status="needs_confirmation", steps_ok=0, steps_fail=0,
                duration_ms=0,
                error="Set confirm_all=true to execute high-risk plans.",
                step_details=[],
            )

        result: PlanResult = await router.route(plan)

        memory.record_plan_executed(
            summary=plan.intent_summary,
            success=result.steps_failed == 0,
            app_opens=[
                s.params.get("app_name", "")
                for s in result.step_results
                if s.plugin == "apps" and s.action == "open"
                and s.status == ExecutionStatus.SUCCESS
            ],
            workflow=next(
                (s.params.get("workflow_name") for s in result.step_results
                 if s.plugin == "workflows" and s.status == ExecutionStatus.SUCCESS),
                None,
            ),
            files_accessed=[
                s.result.get("path", "")
                for s in result.step_results
                if s.plugin == "files" and s.status == ExecutionStatus.SUCCESS
                and s.result
            ],
        )

        return ExecuteResponse(
            plan_id=plan.id,
            summary=plan.intent_summary,
            confidence=plan.confidence,
            risk=plan.estimated_risk.value,
            status=result.status.value,
            steps_ok=result.steps_succeeded,
            steps_fail=result.steps_failed,
            duration_ms=result.duration_ms,
            error=result.error_summary,
            step_details=[
                {
                    "plugin": s.plugin, "action": s.action,
                    "status": s.status.value, "error": s.error,
                    "result": s.result,
                }
                for s in result.step_results
            ],
        )

    # ── /stream (WebSocket) ───────────────────────────────────────────────────

    @app.websocket("/stream")
    async def stream(ws: WebSocket):
        await ws.accept()
        try:
            raw  = await ws.receive_text()
            data = json.loads(raw)
            text = data.get("input", "").strip()
            if not text:
                await ws.send_json({"event": "error", "message": "No input"})
                return

            await ws.send_json({"event": "parsing"})
            plan = await engine.parse(text)

            await ws.send_json({
                "event":   "plan",
                "summary": plan.intent_summary,
                "steps":   len(plan.steps),
                "risk":    plan.estimated_risk.value,
            })

            if plan.is_ambiguous or plan.is_empty():
                await ws.send_json({
                    "event":   "clarify",
                    "message": plan.clarification_needed or "Nothing to do.",
                })
                return

            result = await router.route(plan)

            for s in result.step_results:
                await ws.send_json({
                    "event":  "step",
                    "plugin": s.plugin, "action": s.action,
                    "status": s.status.value,
                    "error":  s.error,
                    "result": s.result,
                })

            await ws.send_json({
                "event":       "done",
                "status":      result.status.value,
                "ok":          result.steps_succeeded,
                "fail":        result.steps_failed,
                "duration_ms": result.duration_ms,
            })

        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.exception("WebSocket error")
            try:
                await ws.send_json({"event": "error", "message": str(e)})
            except Exception:
                pass

    # ── /status ───────────────────────────────────────────────────────────────

    @app.get("/status")
    async def status():
        return {
            "peter_version": "0.4.0",
            "session":       memory.session.as_dict(),
            "top_apps":      memory.user.top_apps(5),
            "top_workflows": memory.user.top_workflows(5),
            "context":       session.context_for_prompt(),
            "timestamp":     datetime.now().isoformat(),
        }

    # ── /plugins ──────────────────────────────────────────────────────────────

    @app.get("/plugins")
    async def plugins():
        return {"plugins": reg.all_schemas()}

    # ── /history ──────────────────────────────────────────────────────────────

    @app.get("/history")
    async def history(limit: int = 20, event: str | None = None):
        records = memory.audit.search(event_type=event, limit=limit)
        return {"records": records, "count": len(records)}

    # ── /memory/search ────────────────────────────────────────────────────────

    @app.post("/memory/search")
    async def memory_search(req: MemorySearchRequest):
        since = datetime.fromisoformat(req.since_iso) if req.since_iso else None
        until = datetime.fromisoformat(req.until_iso) if req.until_iso else None
        records = memory.audit.search(
            query=req.query, event_type=req.event_type,
            since=since, until=until, limit=req.limit,
        )
        return {"records": records, "count": len(records)}

    # ── /memory/what ──────────────────────────────────────────────────────────

    @app.get("/memory/what")
    async def memory_what(when: str = "today"):
        records = memory.audit.what_was_i_doing(when)
        return {"when": when, "records": records, "count": len(records)}

    # ── /runtime/status ───────────────────────────────────────────────────────

    @app.get("/runtime/status")
    async def runtime_status():
        return {
            "bus": bus.status(),
            "tasks": task_manager.list_tasks(),
            "browser": {
                "connected": browser_session.connected,
                "tabs":      len(browser_session.tabs),
                "active_tab": (
                    browser_session.active_tab.as_dict()
                    if browser_session.active_tab else None
                ),
            },
            "tracer":    tracer.status(),
            "session":   session.context_snapshot(),
            "schedules": scheduler.list_schedules(),
        }

    # ── /runtime/traces ───────────────────────────────────────────────────────

    @app.get("/runtime/traces")
    async def runtime_traces(n: int = 20):
        return {
            "traces":  tracer.recent_traces(n),
            "active":  tracer.active_traces(),
            "metrics": tracer.metrics_summary(),
        }

    # ── /runtime/tasks ────────────────────────────────────────────────────────

    @app.get("/runtime/tasks")
    async def runtime_tasks():
        return {"tasks": task_manager.list_tasks()}

    @app.delete("/runtime/tasks/{task_id}")
    async def cancel_task(task_id: str):
        ok = await task_manager.cancel(task_id)
        return {"cancelled": ok, "task_id": task_id}

    # ── /runtime/bus ──────────────────────────────────────────────────────────

    @app.get("/runtime/bus")
    async def runtime_bus(n: int = 30):
        recent = bus.recent_events(n)
        return {
            "status": bus.status(),
            "recent_events": [
                {
                    "type": type(e).__name__,
                    "ts":   e.ts.isoformat(),
                    "trace_id": e.trace_id,
                    **{k: v for k, v in e.__dict__.items()
                       if k not in ("ts", "event_id", "trace_id")},
                }
                for e in recent
            ],
            "dlq": [
                {"event": type(ev).__name__, "handler": h, "error": tb[:200]}
                for ev, h, tb in bus.dlq()
            ],
        }

    # ── /runtime/schedule ─────────────────────────────────────────────────────

    @app.post("/runtime/schedule")
    async def create_schedule(req: ScheduleRequest):
        if req.kind == "recurring" and not req.interval:
            return JSONResponse(
                status_code=400,
                content={"error": "interval (seconds) required for recurring jobs"},
            )
        task_id = await scheduler.schedule(
            name=req.name,
            description=req.description,
            kind=req.kind,
            action={"plugin": req.plugin, "action": req.action, "params": req.params},
            interval=req.interval,
            delay=req.delay,
            persist=req.persist,
        )
        return {"scheduled": True, "name": req.name, "task_id": task_id}

    @app.delete("/runtime/schedule/{name}")
    async def cancel_schedule(name: str):
        ok = await scheduler.cancel_by_name(name)
        return {"cancelled": ok, "name": name}

    @app.get("/runtime/schedules")
    async def list_schedules():
        return {"schedules": scheduler.list_schedules()}

    # ── /runtime/browser ─────────────────────────────────────────────────────

    @app.get("/runtime/browser")
    async def runtime_browser():
        tabs = await browser_session.get_tabs()
        return {
            "connected":  browser_session.connected,
            "active_tab": browser_session.active_tab.as_dict() if browser_session.active_tab else None,
            "tabs":       [t.as_dict() for t in tabs],
        }

    @app.post("/runtime/browser/connect")
    async def browser_connect():
        ok = await browser_session.ensure_connected()
        return {
            "connected": ok,
            "tabs":      len(browser_session.tabs),
        }

    return app


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    print("\n[PETER Server] Starting on http://localhost:7799\n")
    uvicorn.run(
        "peter.server:build_app",
        factory=True,
        host="127.0.0.1",
        port=7799,
        log_level="warning",
    )