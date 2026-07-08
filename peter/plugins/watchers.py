"""
PETER Filesystem Watcher Plugin
=================================
Watch directories for file events and emit them into the event bus.
Triggers workflows reactively — no polling.

Requires: pip install watchdog

Actions
-------
  watch_directory    — start watching a directory
  stop_watching      — stop a watcher by path
  list_watchers      — list active watchers
  trigger_on_create  — register a workflow to run on file creation

Events emitted to bus
---------------------
  FileCreated / FileModified / FileDeleted / FileMovedOrRenamed

Example intents (future NLP routing)
-------------------------------------
  "watch Downloads for new PDFs"
  "when a screenshot appears on Desktop, move it to Pictures"
  "notify me when anything changes in my project folder"
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.watchers")


@dataclass
class WatcherConfig:
    watcher_id:     str
    path:           str
    recursive:      bool = False
    patterns:       list[str] = field(default_factory=lambda: ["*"])
    on_create_workflow: str | None = None    # workflow name to trigger
    on_modify_workflow: str | None = None


class PeterEventHandler:
    """watchdog event handler that publishes to PETER event bus."""

    def __init__(self, loop: asyncio.AbstractEventLoop, bus, config: WatcherConfig):
        self._loop   = loop
        self._bus    = bus
        self._config = config

    def _emit(self, event_obj):
        asyncio.run_coroutine_threadsafe(
            self._bus.publish(event_obj), self._loop
        )

    def dispatch(self, event):
        from watchdog.events import (
            FileCreatedEvent, FileModifiedEvent,
            FileDeletedEvent, FileMovedEvent,
        )
        from peter.runtime.events import (
            FileCreated, FileModified, FileDeleted, FileMovedOrRenamed,
        )

        if isinstance(event, FileCreatedEvent) and not event.is_directory:
            p = Path(event.src_path)
            self._emit(FileCreated(
                path=str(p), directory=str(p.parent),
                name=p.name, extension=p.suffix.lower(),
            ))
            # Trigger workflow if configured
            if self._config.on_create_workflow:
                asyncio.run_coroutine_threadsafe(
                    self._trigger_workflow(self._config.on_create_workflow, str(p)),
                    self._loop,
                )

        elif isinstance(event, FileModifiedEvent) and not event.is_directory:
            self._emit(FileModified(path=event.src_path))
            if self._config.on_modify_workflow:
                asyncio.run_coroutine_threadsafe(
                    self._trigger_workflow(self._config.on_modify_workflow, event.src_path),
                    self._loop,
                )

        elif isinstance(event, FileDeletedEvent):
            self._emit(FileDeleted(path=event.src_path))

        elif isinstance(event, FileMovedEvent):
            self._emit(FileMovedOrRenamed(src_path=event.src_path, dest_path=event.dest_path))

    async def _trigger_workflow(self, workflow_name: str, file_path: str) -> None:
        """Inject a workflow execution into the runtime."""
        # Import lazily to avoid circular deps
        try:
            from peter.plugins.base import registry
            result = await registry.execute("workflows", "run", {"workflow_name": workflow_name})
            if result.success:
                logger.info(f"Watcher triggered workflow '{workflow_name}' for {file_path}")
        except Exception as e:
            logger.error(f"Watcher workflow trigger failed: {e}")


class WatchersPlugin(PeterPlugin):
    name        = "watchers"
    version     = "1.0.0"
    description = "Watch filesystem directories and emit events to the runtime bus."

    capabilities = [
        Capability(
            action="watch_directory",
            description="Start watching a directory for file changes",
            required_params=["path"],
            optional_params=["recursive", "patterns", "on_create_workflow"],
            example_phrases=[
                "watch Downloads folder",
                "monitor Desktop for new files",
                "watch my project folder",
            ],
            risk_level="low",
        ),
        Capability(
            action="stop_watching",
            description="Stop watching a directory",
            required_params=["path"],
            example_phrases=["stop watching Downloads"],
            risk_level="low",
        ),
        Capability(
            action="list_watchers",
            description="List all active directory watchers",
            required_params=[],
            example_phrases=["list active watchers", "what am I watching"],
            risk_level="low",
        ),
    ]

    def __init__(self):
        self._observers: dict[str, object] = {}   # path → Observer
        self._configs:   dict[str, WatcherConfig] = {}
        self._bus = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_bus(self, bus) -> None:
        self._bus = bus

    # ── Actions ───────────────────────────────────────────────────────────────

    async def _watch_directory(self, p: dict) -> ExecutionResult:
        try:
            from watchdog.observers import Observer
        except ImportError:
            return ExecutionResult.fail("Run: pip install watchdog")

        path = Path(p["path"]).expanduser()
        # Resolve common aliases
        aliases = {
            "downloads": Path.home() / "Downloads",
            "desktop":   Path.home() / "Desktop",
            "documents": Path.home() / "Documents",
            "pictures":  Path.home() / "Pictures",
        }
        key = p["path"].lower().strip()
        if key in aliases:
            path = aliases[key]

        if not path.exists():
            return ExecutionResult.fail(f"Directory not found: {path}")

        path_str = str(path)
        if path_str in self._observers:
            return ExecutionResult.ok(message=f"Already watching: {path_str}")

        config = WatcherConfig(
            watcher_id=uuid.uuid4().hex[:8],
            path=path_str,
            recursive=bool(p.get("recursive", False)),
            patterns=p.get("patterns", ["*"]),
            on_create_workflow=p.get("on_create_workflow"),
            on_modify_workflow=p.get("on_modify_workflow"),
        )
        self._configs[path_str] = config

        # Get running loop
        loop = asyncio.get_running_loop()
        handler = PeterEventHandler(loop, self._bus, config)

        observer = Observer()
        observer.schedule(handler, path_str, recursive=config.recursive)
        await asyncio.to_thread(observer.start)

        self._observers[path_str] = observer
        logger.info(f"Watching: {path_str} (recursive={config.recursive})")
        return ExecutionResult.ok(
            message=f"Watching {path_str}",
            watcher_id=config.watcher_id,
            path=path_str,
        )

    async def _stop_watching(self, p: dict) -> ExecutionResult:
        path_str = str(Path(p["path"]).expanduser())
        observer = self._observers.pop(path_str, None)
        if not observer:
            return ExecutionResult.fail(f"Not watching: {path_str}")
        await asyncio.to_thread(observer.stop)
        await asyncio.to_thread(observer.join)
        self._configs.pop(path_str, None)
        logger.info(f"Stopped watching: {path_str}")
        return ExecutionResult.ok(message=f"Stopped watching {path_str}")

    async def _list_watchers(self, _: dict) -> ExecutionResult:
        items = [
            {
                "path":      c.path,
                "recursive": c.recursive,
                "patterns":  c.patterns,
                "on_create_workflow": c.on_create_workflow,
                "watcher_id": c.watcher_id,
            }
            for c in self._configs.values()
        ]
        return ExecutionResult.ok(message=f"{len(items)} active watcher(s)", watchers=items)

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {
            "watch_directory": self._watch_directory,
            "stop_watching":   self._stop_watching,
            "list_watchers":   self._list_watchers,
        }.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")

    async def teardown(self) -> None:
        for obs in self._observers.values():
            try:
                obs.stop()
                obs.join()
            except Exception:
                pass
        self._observers.clear()