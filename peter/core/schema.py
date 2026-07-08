"""
PETER Core Schema — v2
======================
The ActionPlan is the immutable contract between the AI reasoning
layer and the deterministic execution layer.
"""
from __future__ import annotations
from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, Field
from datetime import datetime
import uuid


class RiskLevel(str, Enum):
    LOW      = "low"       # Auto-execute
    MEDIUM   = "medium"    # Notify + undo window
    HIGH     = "high"      # Explicit confirmation
    CRITICAL = "critical"  # Blocked by default


class ExecutionStatus(str, Enum):
    PENDING   = "pending"
    CONFIRMED = "confirmed"
    RUNNING   = "running"
    SUCCESS   = "success"
    FAILED    = "failed"
    SKIPPED   = "skipped"
    CANCELLED = "cancelled"


class FailurePolicy(str, Enum):
    NOTIFY   = "notify_user"
    SKIP     = "skip_step"
    ABORT    = "abort_plan"
    FALLBACK = "use_fallback"


class PreferredMethod(str, Enum):
    API     = "api"
    CLI     = "cli"
    IPC     = "ipc"
    BROWSER = "browser"


RISK_ORDER = [RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL]


class PluginCall(BaseModel):
    id:               str            = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    plugin:           str
    action:           str
    params:           dict[str, Any] = Field(default_factory=dict)
    preferred_method: PreferredMethod = PreferredMethod.CLI
    fallback:         str | None     = None
    on_failure:       FailurePolicy  = FailurePolicy.NOTIFY
    risk_level:       RiskLevel      = RiskLevel.LOW
    timeout_seconds:  int            = 30

    # Set by executor only — never by AI
    status:      ExecutionStatus      = ExecutionStatus.PENDING
    result:      dict[str, Any] | None = None
    error:       str | None            = None
    executed_at: datetime | None       = None

    model_config = {"use_enum_values": False}


class ActionPlan(BaseModel):
    id:         str      = Field(default_factory=lambda: uuid.uuid4().hex)
    created_at: datetime = Field(default_factory=datetime.now)

    raw_input:        str
    intent_summary:   str
    confidence:       float = Field(ge=0.0, le=1.0)

    steps:                list[PluginCall]
    execution_mode:       Literal["sequential", "parallel"] = "sequential"
    requires_confirmation: bool      = False
    estimated_risk:       RiskLevel  = RiskLevel.LOW

    is_ambiguous:        bool      = False
    clarification_needed: str | None = None

    status:       ExecutionStatus = ExecutionStatus.PENDING
    completed_at: datetime | None = None

    model_config = {"use_enum_values": False}

    def highest_risk(self) -> RiskLevel:
        if not self.steps:
            return RiskLevel.LOW
        return max(self.steps, key=lambda s: RISK_ORDER.index(s.risk_level)).risk_level

    def is_empty(self) -> bool:
        return len(self.steps) == 0


class PlanResult(BaseModel):
    plan_id:         str
    status:          ExecutionStatus
    steps_total:     int
    steps_succeeded: int
    steps_failed:    int
    step_results:    list[PluginCall]
    duration_ms:     int
    error_summary:   str | None = None