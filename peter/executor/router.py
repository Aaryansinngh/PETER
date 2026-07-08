"""
PETER Action Router & Executor — v3
=====================================
Changes from v2
---------------
- Publishes runtime events to the event bus at every lifecycle point
- Wraps execution in tracer spans
- No other logic changed (determinism preserved)
"""
from __future__ import annotations
import asyncio
import logging
import time
from datetime import datetime
from typing import Awaitable, Callable

from peter.core.schema import (
    ActionPlan, FailurePolicy, PluginCall,
    PlanResult, RiskLevel, ExecutionStatus, RISK_ORDER,
)
from peter.executor.audit import AuditLogger
from peter.plugins.base import ExecutionResult, PluginRegistry
from peter.runtime.event_bus import bus
from peter.runtime.events import (
    PlanStarted, PlanCompleted, PlanCancelled,
    StepStarted, StepCompleted, StepFailed,
    WorkflowStarted, WorkflowCompleted,
)
from peter.runtime.tracing import tracer

logger = logging.getLogger("peter.executor")

ConfirmCallback = Callable[[ActionPlan, PluginCall | None], Awaitable[bool]]


class PermissionPolicy:
    CONFIRM_THRESHOLD = RiskLevel.HIGH
    BLOCK_THRESHOLD   = RiskLevel.CRITICAL

    @classmethod
    def needs_confirmation(cls, risk: RiskLevel) -> bool:
        return RISK_ORDER.index(risk) >= RISK_ORDER.index(cls.CONFIRM_THRESHOLD)

    @classmethod
    def is_blocked(cls, risk: RiskLevel) -> bool:
        return risk == cls.BLOCK_THRESHOLD


class ActionRouter:
    def __init__(
        self,
        registry: PluginRegistry,
        audit:    AuditLogger,
        confirm_callback: ConfirmCallback | None = None,
    ):
        self._reg     = registry
        self._audit   = audit
        self._confirm = confirm_callback
        self._exec    = PlanExecutor(registry, audit)

    async def route(self, plan: ActionPlan) -> PlanResult:
        self._audit.log_plan_received(plan)

        if PermissionPolicy.is_blocked(plan.highest_risk()):
            self._audit.log_plan_blocked(plan)
            bus.emit(PlanCancelled(plan_id=plan.id, reason="CRITICAL risk blocked"))
            return self._empty_result(plan, ExecutionStatus.CANCELLED,
                                      "Blocked: CRITICAL risk is disabled by default.")

        if plan.is_ambiguous or plan.is_empty():
            return self._empty_result(plan, ExecutionStatus.SKIPPED,
                                      plan.clarification_needed or "No steps to run.")

        if plan.requires_confirmation and self._confirm:
            if not await self._confirm(plan, None):
                self._audit.log_plan_cancelled(plan)
                bus.emit(PlanCancelled(plan_id=plan.id, reason="user cancelled"))
                return self._empty_result(plan, ExecutionStatus.CANCELLED, "User cancelled.")

        plan.status = ExecutionStatus.CONFIRMED
        self._audit.log_plan_confirmed(plan)
        bus.emit(PlanStarted(plan_id=plan.id))
        return await self._exec.run(plan)

    @staticmethod
    def _empty_result(plan: ActionPlan, status: ExecutionStatus, msg: str) -> PlanResult:
        return PlanResult(
            plan_id=plan.id, status=status,
            steps_total=len(plan.steps), steps_succeeded=0, steps_failed=0,
            step_results=[], duration_ms=0, error_summary=msg,
        )


class PlanExecutor:
    def __init__(self, registry: PluginRegistry, audit: AuditLogger):
        self._reg   = registry
        self._audit = audit

    async def run(self, plan: ActionPlan) -> PlanResult:
        t0     = time.monotonic()
        plan.status = ExecutionStatus.RUNNING

        async with tracer.trace(plan_id=plan.id, summary=plan.intent_summary):
            results = (
                await self._parallel(plan)
                if plan.execution_mode == "parallel"
                else await self._sequential(plan)
            )

        ok   = sum(1 for s in results if s.status == ExecutionStatus.SUCCESS)
        fail = sum(1 for s in results if s.status == ExecutionStatus.FAILED)
        ms   = int((time.monotonic() - t0) * 1000)

        plan.status       = ExecutionStatus.SUCCESS if fail == 0 else ExecutionStatus.FAILED
        plan.completed_at = datetime.now()

        errors = "; ".join(s.error for s in results if s.error)
        r = PlanResult(
            plan_id=plan.id,
            status=plan.status,
            steps_total=len(results),
            steps_succeeded=ok,
            steps_failed=fail,
            step_results=results,
            duration_ms=ms,
            error_summary=errors or None,
        )
        self._audit.log_plan_complete(plan, r)
        bus.emit(PlanCompleted(plan_id=plan.id, ok=ok, fail=fail, duration_ms=ms))
        return r

    async def _sequential(self, plan: ActionPlan) -> list[PluginCall]:
        results: list[PluginCall] = []
        for step in plan.steps:
            done = await self._step(plan.id, step)
            results.append(done)
            if done.status == ExecutionStatus.FAILED:
                if step.on_failure == FailurePolicy.ABORT:
                    idx = plan.steps.index(step) + 1
                    for rem in plan.steps[idx:]:
                        rem.status = ExecutionStatus.SKIPPED
                        results.append(rem)
                    break
        return results

    async def _parallel(self, plan: ActionPlan) -> list[PluginCall]:
        return list(await asyncio.gather(
            *[self._step(plan.id, s) for s in plan.steps]
        ))

    async def _step(self, plan_id: str, step: PluginCall) -> PluginCall:
        step.status = ExecutionStatus.RUNNING
        self._audit.log_step_start(step)
        t0 = time.monotonic()

        bus.emit(StepStarted(
            plan_id=plan_id, step_id=step.id,
            plugin=step.plugin, action=step.action, params=step.params,
        ))

        async with tracer.span(plan_id, step.plugin, step.action):
            try:
                result: ExecutionResult = await self._reg.execute(
                    step.plugin, step.action, step.params
                )
                ms = int((time.monotonic() - t0) * 1000)

                if result.success:
                    if step.plugin == "workflows" and "steps" in result.data:
                        wf_name = result.data.get("workflow_name", "")
                        bus.emit(WorkflowStarted(
                            workflow_name=wf_name,
                            step_count=len(result.data["steps"]),
                        ))
                        sub_results = await self._expand_workflow(plan_id, result.data["steps"])
                        all_ok = all(s.status == ExecutionStatus.SUCCESS for s in sub_results)
                        ok_c  = sum(1 for s in sub_results if s.status == ExecutionStatus.SUCCESS)
                        fail_c = sum(1 for s in sub_results if s.status == ExecutionStatus.FAILED)
                        bus.emit(WorkflowCompleted(workflow_name=wf_name, ok=ok_c, fail=fail_c))
                        step.status = ExecutionStatus.SUCCESS if all_ok else ExecutionStatus.FAILED
                        step.result = {
                            "workflow": wf_name,
                            "sub_steps": len(sub_results),
                            "sub_results": [
                                {"plugin": s.plugin, "action": s.action,
                                 "status": s.status.value, "error": s.error}
                                for s in sub_results
                            ],
                        }
                    else:
                        step.status = ExecutionStatus.SUCCESS
                        step.result = result.data

                    bus.emit(StepCompleted(
                        plan_id=plan_id, step_id=step.id,
                        plugin=step.plugin, action=step.action,
                        duration_ms=ms, result=step.result or {},
                    ))
                    logger.info(f"[OK]   {step.plugin}.{step.action} — {result.message}")
                else:
                    step.status = ExecutionStatus.FAILED
                    step.error  = result.error
                    bus.emit(StepFailed(
                        plan_id=plan_id, step_id=step.id,
                        plugin=step.plugin, action=step.action,
                        error=result.error or "", duration_ms=ms,
                    ))
                    logger.warning(f"[FAIL] {step.plugin}.{step.action} — {result.error}")

                    if step.fallback and step.on_failure == FailurePolicy.FALLBACK:
                        step = await self._fallback(step)

            except Exception as e:
                ms = int((time.monotonic() - t0) * 1000)
                step.status = ExecutionStatus.FAILED
                step.error  = str(e)
                bus.emit(StepFailed(
                    plan_id=plan_id, step_id=step.id,
                    plugin=step.plugin, action=step.action,
                    error=str(e), duration_ms=ms,
                ))
                logger.exception(f"[ERR]  {step.plugin}.{step.action}")

        step.executed_at = datetime.now()
        self._audit.log_step_complete(step)
        return step

    async def _expand_workflow(self, plan_id: str, raw_steps: list[dict]) -> list[PluginCall]:
        calls = []
        for s in raw_steps:
            calls.append(PluginCall(
                plugin=s["plugin"], action=s["action"],
                params=s.get("params", {}),
                on_failure=FailurePolicy.NOTIFY,
            ))

        results = []
        for step in calls:
            done = await self._step(plan_id, step)
            results.append(done)
        return results

    async def _fallback(self, step: PluginCall) -> PluginCall:
        try:
            parts = (step.fallback or "").split(".", 1)
            if len(parts) != 2:
                return step
            fb_plugin, fb_action = parts
            r = await self._reg.execute(fb_plugin, fb_action, step.params)
            if r.success:
                step.status = ExecutionStatus.SUCCESS
                step.result = r.data
                step.error  = None
                logger.info(f"Fallback OK: {step.fallback}")
        except Exception as e:
            logger.warning(f"Fallback failed: {e}")
        return step