"""
PETER Runtime Event Bus
========================
Async pub/sub backbone for the entire runtime.

Features
--------
- Typed events (dataclasses, not dicts)
- Wildcard subscriptions  ("*" or base class)
- Async listeners          (coroutines only)
- Per-event tracing        (trace_id propagation)
- Replay buffer            (configurable size, new subscribers can replay)
- Persistence hooks        (attach any async sink)
- Dead-letter queue        (failed handlers don't crash the bus)
- Runtime metrics          (publish count, listener errors)

Usage
-----
    bus = EventBus()

    @bus.on(StepCompleted)
    async def handle(evt: StepCompleted):
        ...

    await bus.publish(StepCompleted(plan_id="x", ...))

    # wildcard
    @bus.on("*")
    async def log_all(evt):
        ...

    # replay last 100 events to a new subscriber
    bus.on(StepCompleted, replay=True)(handler)
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, Type

from peter.runtime.events import PeterEvent

logger = logging.getLogger("peter.runtime.bus")

AsyncHandler = Callable[[Any], Coroutine[Any, Any, None]]
PersistenceSink = Callable[[PeterEvent], Coroutine[Any, Any, None]]


@dataclass
class _Subscription:
    handler:    AsyncHandler
    event_type: type | str          # concrete type OR "*"
    replay:     bool = False
    sub_id:     str  = field(default_factory=lambda: __import__("uuid").uuid4().hex[:8])


@dataclass
class BusMetrics:
    published:     int = 0
    handler_errors: int = 0
    dlq_size:      int = 0


class EventBus:
    """
    Central async event bus. One instance lives for the lifetime of the runtime.
    Access via module-level `bus` singleton.
    """

    def __init__(self, replay_buffer_size: int = 500):
        # event_type → list of subscriptions
        self._subs: dict[type | str, list[_Subscription]] = defaultdict(list)
        self._wildcard: list[_Subscription] = []

        # Replay buffer: circular deque of recent events
        self._replay: deque[PeterEvent] = deque(maxlen=replay_buffer_size)

        # Persistence sinks (e.g. write to JSONL, SQLite, etc.)
        self._sinks: list[PersistenceSink] = []

        # Dead-letter queue
        self._dlq: deque[tuple[PeterEvent, str, str]] = deque(maxlen=200)

        self.metrics = BusMetrics()
        self._lock = asyncio.Lock()

    # ── Subscribe ─────────────────────────────────────────────────────────────

    def on(
        self,
        event_type: type | str,
        *,
        replay: bool = False,
    ) -> Callable[[AsyncHandler], AsyncHandler]:
        """
        Decorator. event_type can be:
          - A concrete PeterEvent subclass
          - A base class (matches all subclasses)
          - The string "*"  (matches everything)
        """
        def decorator(handler: AsyncHandler) -> AsyncHandler:
            sub = _Subscription(handler=handler, event_type=event_type, replay=replay)
            if event_type == "*":
                self._wildcard.append(sub)
            else:
                self._subs[event_type].append(sub)

            # Replay recent events to this subscriber immediately
            if replay:
                asyncio.get_event_loop().call_soon(
                    lambda: asyncio.ensure_future(self._replay_to(sub))
                )

            logger.debug(f"Bus: subscribed {handler.__name__} → {event_type}")
            return handler
        return decorator

    def subscribe(
        self,
        event_type: type | str,
        handler: AsyncHandler,
        *,
        replay: bool = False,
    ) -> str:
        """Programmatic (non-decorator) subscribe. Returns sub_id."""
        sub = _Subscription(handler=handler, event_type=event_type, replay=replay)
        if event_type == "*":
            self._wildcard.append(sub)
        else:
            self._subs[event_type].append(sub)
        if replay:
            asyncio.ensure_future(self._replay_to(sub))
        return sub.sub_id

    def unsubscribe(self, sub_id: str) -> bool:
        for lst in list(self._subs.values()) + [self._wildcard]:
            for sub in lst:
                if sub.sub_id == sub_id:
                    lst.remove(sub)
                    return True
        return False

    # ── Publish ───────────────────────────────────────────────────────────────

    async def publish(self, event: PeterEvent, *, trace_id: str | None = None) -> None:
        """
        Publish an event to all matching subscribers.
        Never raises — failed handlers go to DLQ.
        """
        if trace_id:
            event.trace_id = trace_id

        self._replay.append(event)
        self.metrics.published += 1

        handlers = self._collect_handlers(event)

        # Run all handlers concurrently; catch individual failures
        if handlers:
            await asyncio.gather(
                *[self._invoke(sub, event) for sub in handlers],
                return_exceptions=True,
            )

        # Persistence sinks (fire-and-forget, isolated)
        for sink in self._sinks:
            asyncio.ensure_future(self._invoke_sink(sink, event))

    def emit(self, event: PeterEvent, *, trace_id: str | None = None) -> None:
        """
        Fire-and-forget publish. Safe to call from sync code.
        """
        asyncio.ensure_future(self.publish(event, trace_id=trace_id))

    # ── Persistence sinks ─────────────────────────────────────────────────────

    def add_sink(self, sink: PersistenceSink) -> None:
        """Attach an async sink called for every published event."""
        self._sinks.append(sink)

    def remove_sink(self, sink: PersistenceSink) -> None:
        self._sinks = [s for s in self._sinks if s is not sink]

    # ── Internal ──────────────────────────────────────────────────────────────

    def _collect_handlers(self, event: PeterEvent) -> list[_Subscription]:
        matched: list[_Subscription] = []
        event_cls = type(event)

        # Exact type match
        if event_cls in self._subs:
            matched.extend(self._subs[event_cls])

        # Base-class subscriptions (e.g. subscribe to PeterEvent to catch all)
        for sub_type, subs in self._subs.items():
            if sub_type is event_cls:
                continue
            if isinstance(sub_type, type) and isinstance(event, sub_type):
                matched.extend(subs)

        # Wildcards
        matched.extend(self._wildcard)
        return matched

    async def _invoke(self, sub: _Subscription, event: PeterEvent) -> None:
        t0 = time.monotonic()
        try:
            await sub.handler(event)
        except Exception:
            ms = int((time.monotonic() - t0) * 1000)
            tb = traceback.format_exc()
            self.metrics.handler_errors += 1
            self._dlq.append((event, sub.handler.__name__, tb))
            self.metrics.dlq_size = len(self._dlq)
            logger.error(
                f"Bus handler error [{sub.handler.__name__}] "
                f"on {type(event).__name__} after {ms}ms:\n{tb}"
            )

    async def _invoke_sink(self, sink: PersistenceSink, event: PeterEvent) -> None:
        try:
            await sink(event)
        except Exception as e:
            logger.error(f"Bus sink error: {e}")

    async def _replay_to(self, sub: _Subscription) -> None:
        for event in list(self._replay):
            if sub.event_type == "*":
                await self._invoke(sub, event)
            elif isinstance(sub.event_type, type) and isinstance(event, sub.event_type):
                await self._invoke(sub, event)

    # ── Introspection ─────────────────────────────────────────────────────────

    def recent_events(self, n: int = 50) -> list[PeterEvent]:
        return list(self._replay)[-n:]

    def dlq(self) -> list[tuple[PeterEvent, str, str]]:
        return list(self._dlq)

    def subscriber_count(self) -> int:
        return sum(len(v) for v in self._subs.values()) + len(self._wildcard)

    def status(self) -> dict:
        return {
            "published":      self.metrics.published,
            "handler_errors": self.metrics.handler_errors,
            "dlq_size":       self.metrics.dlq_size,
            "subscribers":    self.subscriber_count(),
            "replay_buffer":  len(self._replay),
            "sinks":          len(self._sinks),
        }


# ── Module-level singleton ────────────────────────────────────────────────────
# Import this everywhere: `from peter.runtime.event_bus import bus`

bus = EventBus()