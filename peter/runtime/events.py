"""
PETER Runtime Events — typed event definitions.
All inter-component communication flows through these.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import uuid


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now()


# ── Base ──────────────────────────────────────────────────────────────────────

@dataclass
class PeterEvent:
    event_id:   str      = field(default_factory=_id)
    ts:         datetime = field(default_factory=_now)
    trace_id:   str | None = None


# ── Intent / Plan ─────────────────────────────────────────────────────────────

@dataclass
class IntentParsed(PeterEvent):
    raw_input:      str   = ""
    intent_summary: str   = ""
    confidence:     float = 0.0
    source:         str   = ""
    plan_id:        str   = ""

@dataclass
class PlanCreated(PeterEvent):
    plan_id:    str   = ""
    summary:    str   = ""
    steps:      int   = 0
    risk:       str   = "low"
    confidence: float = 0.0

@dataclass
class PlanStarted(PeterEvent):
    plan_id: str = ""

@dataclass
class PlanCompleted(PeterEvent):
    plan_id:     str = ""
    ok:          int = 0
    fail:        int = 0
    duration_ms: int = 0

@dataclass
class PlanCancelled(PeterEvent):
    plan_id: str = ""
    reason:  str = ""


# ── Steps ─────────────────────────────────────────────────────────────────────

@dataclass
class StepStarted(PeterEvent):
    plan_id: str  = ""
    step_id: str  = ""
    plugin:  str  = ""
    action:  str  = ""
    params:  dict = field(default_factory=dict)

@dataclass
class StepCompleted(PeterEvent):
    plan_id:     str  = ""
    step_id:     str  = ""
    plugin:      str  = ""
    action:      str  = ""
    duration_ms: int  = 0
    result:      dict = field(default_factory=dict)

@dataclass
class StepFailed(PeterEvent):
    plan_id:     str = ""
    step_id:     str = ""
    plugin:      str = ""
    action:      str = ""
    error:       str = ""
    duration_ms: int = 0


# ── Workflows ─────────────────────────────────────────────────────────────────

@dataclass
class WorkflowStarted(PeterEvent):
    workflow_name: str = ""
    step_count:    int = 0

@dataclass
class WorkflowCompleted(PeterEvent):
    workflow_name: str = ""
    ok:            int = 0
    fail:          int = 0


# ── Plugins ───────────────────────────────────────────────────────────────────

@dataclass
class PluginLoaded(PeterEvent):
    plugin_name: str = ""
    version:     str = ""

@dataclass
class PluginFailed(PeterEvent):
    plugin_name: str = ""
    error:       str = ""


# ── Memory ────────────────────────────────────────────────────────────────────

@dataclass
class MemoryUpdated(PeterEvent):
    kind:    str  = ""
    payload: dict = field(default_factory=dict)


# ── Browser ───────────────────────────────────────────────────────────────────

@dataclass
class BrowserConnected(PeterEvent):
    port:      int = 9222
    tab_count: int = 0

@dataclass
class BrowserDisconnected(PeterEvent):
    reason: str = ""

@dataclass
class BrowserTabChanged(PeterEvent):
    tab_id: str = ""
    url:    str = ""
    title:  str = ""

@dataclass
class TabCreated(PeterEvent):
    tab_id: str = ""
    url:    str = ""

@dataclass
class TabClosed(PeterEvent):
    tab_id: str = ""

@dataclass
class URLChanged(PeterEvent):
    tab_id: str = ""
    url:    str = ""
    title:  str = ""


# ── Filesystem ────────────────────────────────────────────────────────────────

@dataclass
class FileCreated(PeterEvent):
    path:      str = ""
    directory: str = ""
    name:      str = ""
    extension: str = ""

@dataclass
class FileModified(PeterEvent):
    path: str = ""

@dataclass
class FileDeleted(PeterEvent):
    path: str = ""

@dataclass
class FileMovedOrRenamed(PeterEvent):
    src_path:  str = ""
    dest_path: str = ""


# ── Tasks ─────────────────────────────────────────────────────────────────────

@dataclass
class TaskScheduled(PeterEvent):
    task_id:   str = ""
    task_name: str = ""
    kind:      str = ""

@dataclass
class TaskStarted(PeterEvent):
    task_id:   str = ""
    task_name: str = ""

@dataclass
class TaskCompleted(PeterEvent):
    task_id:   str = ""
    task_name: str = ""

@dataclass
class TaskFailed(PeterEvent):
    task_id:   str = ""
    task_name: str = ""
    error:     str = ""

@dataclass
class TaskCancelled(PeterEvent):
    task_id:   str = ""
    task_name: str = ""


# ── Voice ─────────────────────────────────────────────────────────────────────

@dataclass
class VoiceTranscribed(PeterEvent):
    text:        str   = ""
    confidence:  float = 0.0
    duration_ms: int   = 0

@dataclass
class VoiceListeningStarted(PeterEvent):
    pass

@dataclass
class VoiceListeningStopped(PeterEvent):
    pass


# ── Session ───────────────────────────────────────────────────────────────────

@dataclass
class SessionStarted(PeterEvent):
    pass

@dataclass
class SessionShutdown(PeterEvent):
    pass