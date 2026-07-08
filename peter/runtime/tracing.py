"""
PETER Runtime Tracing & Observability
=======================================
Execution traces, plugin timing, latency tracking, structured metrics.

Every plan execution gets a Trace. Every step gets a Span.
Traces are stored in memory (ring buffer) and optionally persisted.

Usage
-----
    from peter.runtime.tracing import tracer

    async with tracer.trace(plan_id="abc", summary="open chrome") as t:
        async with t.span("apps", "open"):
            ...

    tracer.get_trace("abc")
    tracer.recent_traces(10)
    tracer.metrics_summary()
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger("peter.runtime.tracing")


@dataclass
class Span:
    span_id:   str
    plugin:    str
    action:    str
    started_at: float = field(default_factory=time.monotonic)
    ended_at:   float | None = None
    success:    bool | None  = None
    error:      str  | None  = None
    metadata:   dict         = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        if self.ended_at is None:
            return int((time.monotonic() - self.started_at) * 1000)
        return int((self.ended_at - self.started_at) * 1000)

    def finish(self, success: bool, error: str | None = None) -> None:
        self.ended_at = time.monotonic()
        self.success  = success
        self.error    = error

    def as_dict(self) -> dict:
        return {
            "span_id":     self.span_id,
            "plugin":      self.plugin,
            "action":      self.action,
            "duration_ms": self.duration_ms,
            "success":     self.success,
            "error":       self.error,
            "metadata":    self.metadata,
        }


@dataclass
class Trace:
    trace_id:   str
    plan_id:    str
    summary:    str
    started_at: float    = field(default_factory=time.monotonic)
    ended_at:   float | None = None
    spans:      list[Span]  = field(default_factory=list)
    intent_source: str = ""    # "rule:apps:open" | "ollama" | "claude"
    confidence:    float = 0.0
    metadata:      dict  = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        if self.ended_at is None:
            return int((time.monotonic() - self.started_at) * 1000)
        return int((self.ended_at - self.started_at) * 1000)

    def finish(self) -> None:
        self.ended_at = time.monotonic()

    def add_span(self, plugin: str, action: str) -> Span:
        import uuid
        span = Span(span_id=uuid.uuid4().hex[:8], plugin=plugin, action=action)
        self.spans.append(span)
        return span

    def as_dict(self) -> dict:
        return {
            "trace_id":     self.trace_id,
            "plan_id":      self.plan_id,
            "summary":      self.summary,
            "duration_ms":  self.duration_ms,
            "intent_source": self.intent_source,
            "confidence":   self.confidence,
            "spans":        [s.as_dict() for s in self.spans],
            "metadata":     self.metadata,
        }


@dataclass
class PluginMetrics:
    plugin:        str
    action:        str
    call_count:    int   = 0
    success_count: int   = 0
    failure_count: int   = 0
    total_ms:      int   = 0
    min_ms:        int   = 999_999
    max_ms:        int   = 0

    @property
    def avg_ms(self) -> float:
        return self.total_ms / self.call_count if self.call_count else 0.0

    @property
    def success_rate(self) -> float:
        return self.success_count / self.call_count if self.call_count else 0.0

    def record(self, duration_ms: int, success: bool) -> None:
        self.call_count    += 1
        self.total_ms      += duration_ms
        self.min_ms         = min(self.min_ms, duration_ms)
        self.max_ms         = max(self.max_ms, duration_ms)
        if success:
            self.success_count += 1
        else:
            self.failure_count += 1

    def as_dict(self) -> dict:
        return {
            "plugin":       self.plugin,
            "action":       self.action,
            "calls":        self.call_count,
            "success_rate": f"{self.success_rate:.0%}",
            "avg_ms":       round(self.avg_ms),
            "min_ms":       self.min_ms,
            "max_ms":       self.max_ms,
        }


class Tracer:
    """
    Runtime tracer. One instance per process.
    Attach via `from peter.runtime.tracing import tracer`.
    """

    def __init__(self, buffer_size: int = 200):
        self._traces:  deque[Trace]                  = deque(maxlen=buffer_size)
        self._active:  dict[str, Trace]              = {}   # plan_id → Trace
        self._metrics: dict[tuple, PluginMetrics]    = defaultdict(
            lambda: PluginMetrics(plugin="", action="")
        )

    # ── Trace context manager ─────────────────────────────────────────────────

    @asynccontextmanager
    async def trace(self, plan_id: str, summary: str, **meta):
        import uuid
        t = Trace(
            trace_id=uuid.uuid4().hex[:10],
            plan_id=plan_id,
            summary=summary,
            metadata=meta,
        )
        self._active[plan_id] = t
        try:
            yield t
        finally:
            t.finish()
            self._traces.append(t)
            self._active.pop(plan_id, None)
            logger.debug(f"Trace finished: {summary} [{t.duration_ms}ms, {len(t.spans)} spans]")

    @asynccontextmanager
    async def span(self, plan_id: str, plugin: str, action: str):
        trace = self._active.get(plan_id)
        span  = trace.add_span(plugin, action) if trace else Span(
            span_id="orphan", plugin=plugin, action=action
        )
        try:
            yield span
            span.finish(success=True)
        except Exception as e:
            span.finish(success=False, error=str(e))
            raise
        finally:
            key = (plugin, action)
            m   = self._metrics[key]
            m.plugin = plugin
            m.action = action
            m.record(span.duration_ms, span.success or False)

    # ── Query ─────────────────────────────────────────────────────────────────

    def get_trace(self, plan_id: str) -> Trace | None:
        # Check active first
        if plan_id in self._active:
            return self._active[plan_id]
        for t in reversed(self._traces):
            if t.plan_id == plan_id:
                return t
        return None

    def recent_traces(self, n: int = 20) -> list[dict]:
        return [t.as_dict() for t in list(self._traces)[-n:]]

    def active_traces(self) -> list[dict]:
        return [t.as_dict() for t in self._active.values()]

    def metrics_summary(self) -> list[dict]:
        return sorted(
            [m.as_dict() for m in self._metrics.values()],
            key=lambda x: -x["calls"],
        )

    def intent_source_breakdown(self) -> dict:
        counts: dict[str, int] = defaultdict(int)
        for t in self._traces:
            counts[t.intent_source or "unknown"] += 1
        return dict(counts)

    def status(self) -> dict:
        durations = [t.duration_ms for t in self._traces if t.ended_at]
        return {
            "total_traces":  len(self._traces),
            "active_traces": len(self._active),
            "avg_plan_ms":   round(sum(durations) / len(durations)) if durations else 0,
            "plugins_tracked": len(self._metrics),
            "intent_sources": self.intent_source_breakdown(),
        }


# ── Singleton ─────────────────────────────────────────────────────────────────
tracer = Tracer()