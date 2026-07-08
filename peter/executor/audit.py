"""
PETER Audit Logger — v2
========================
Append-only JSONL log. Every plan and step is recorded.
Written with an explicit UTF-8 open — never affected by
the console encoding on Windows.
"""
from __future__ import annotations
import json
import logging
from datetime import datetime
from pathlib import Path

from peter.core.schema import ActionPlan, PluginCall, PlanResult

logger    = logging.getLogger("peter.audit")
AUDIT_DIR  = Path.home() / ".peter" / "logs"
AUDIT_FILE = AUDIT_DIR / "audit.jsonl"


class AuditLogger:
    def __init__(self, path: Path = AUDIT_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, event: str, data: dict) -> None:
        record = {"ts": datetime.now().isoformat(), "event": event, **data}
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.error(f"Audit write failed: {e}")

    def log_plan_received(self, plan: ActionPlan):
        self._write("PLAN_RECEIVED", {
            "plan_id": plan.id, "input": plan.raw_input,
            "summary": plan.intent_summary, "confidence": plan.confidence,
            "steps": len(plan.steps), "risk": plan.estimated_risk.value,
            "confirm": plan.requires_confirmation,
        })

    def log_plan_confirmed(self, plan: ActionPlan):
        self._write("PLAN_CONFIRMED", {"plan_id": plan.id})

    def log_plan_cancelled(self, plan: ActionPlan):
        self._write("PLAN_CANCELLED", {"plan_id": plan.id, "input": plan.raw_input})

    def log_plan_blocked(self, plan: ActionPlan):
        self._write("PLAN_BLOCKED", {
            "plan_id": plan.id, "input": plan.raw_input,
            "risk": plan.estimated_risk.value,
        })

    def log_plan_complete(self, plan: ActionPlan, result: PlanResult):
        self._write("PLAN_COMPLETE", {
            "plan_id": plan.id, "status": result.status.value,
            "ok": result.steps_succeeded, "fail": result.steps_failed,
            "ms": result.duration_ms, "error": result.error_summary,
        })

    def log_step_start(self, step: PluginCall):
        self._write("STEP_START", {
            "id": step.id, "plugin": step.plugin,
            "action": step.action, "params": step.params,
        })

    def log_step_complete(self, step: PluginCall):
        self._write("STEP_COMPLETE", {
            "id": step.id, "plugin": step.plugin,
            "action": step.action, "status": step.status.value,
            "result": step.result, "error": step.error,
        })