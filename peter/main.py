"""
PETER — Personal Execution and Task Engine Runtime
====================================================
Runtime boot sequence:

  1. Event bus starts (module import)
  2. Singletons attach to bus (browser_session, session engine, task_manager)
  3. Plugin registry initialized
  4. Browser session heartbeat starts
  5. Scheduler restores persisted jobs
  6. Session snapshot restored
  7. REPL / Server starts

Everything beyond the REPL is event-driven and persistent.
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
import logging
from pathlib import Path

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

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

# ── Runtime singletons (import order matters) ─────────────────────────────────
from peter.runtime.event_bus import bus
from peter.runtime.events import SessionStarted, SessionShutdown, VoiceTranscribed
from peter.runtime.tasks import task_manager
from peter.runtime.scheduler import scheduler
from peter.runtime.browser_session import browser_session
from peter.runtime.session import session
from peter.runtime.tracing import tracer

# ── Core ──────────────────────────────────────────────────────────────────────
from peter.core.memory import MemoryManager
from peter.core.schema import ActionPlan, ExecutionStatus, PluginCall, PlanResult, RiskLevel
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

console = Console()
VERSION = "0.4.0"

BANNER = f"""
[bold cyan]██████╗ ███████╗████████╗███████╗██████╗[/bold cyan]
[bold cyan]██╔══██╗██╔════╝╚══██╔══╝██╔════╝██╔══██╗[/bold cyan]
[bold cyan]██████╔╝█████╗     ██║   █████╗  ██████╔╝[/bold cyan]
[bold cyan]██╔═══╝ ██╔══╝     ██║   ██╔══╝  ██╔══██╗[/bold cyan]
[bold cyan]██║     ███████╗   ██║   ███████╗██║  ██║[/bold cyan]
[bold cyan]╚═╝     ╚══════╝   ╚═╝   ╚══════╝╚═╝  ╚═╝[/bold cyan]
[dim]Personal Execution and Task Engine Runtime  v{VERSION}[/dim]
[dim]AI decides. Systems execute.[/dim]
"""

HELP_TEXT = """[bold]Apps[/bold]
  open chrome / vscode / spotify / netflix
  close discord / focus terminal

[bold]Browser[/bold]
  go to youtube.com / search google for X
  what page am I on / list tabs / new tab / close tab

[bold]Files[/bold]
  find my ML assignment PDF / show recent files
  move resume.pdf to Desktop

[bold]Contacts[/bold]
  add contact Rahul +91-98765-43210
  list my contacts / find contact priya

[bold]Spotify[/bold]
  play lofi music / pause / next / set volume to 60

[bold]Gmail[/bold]
  check my email / search emails from rahul
  send email to x@y.com subject Hello body Hi

[bold]Workflows[/bold]
  start coding / research mode / focus mode
  morning setup / list workflows

[bold]Watchers[/bold]
  watch Downloads folder
  list active watchers / stop watching Downloads

[bold]Runtime[/bold]
  runtime status    — event bus, tasks, browser, tracer
  task list         — background tasks
  recent traces     — last N execution traces
  bus status        — event bus metrics

[bold]Memory[/bold]
  what was I doing yesterday / last tuesday

[bold]Meta[/bold]
  plugins / status / help / exit"""


async def _confirm(plan: ActionPlan, _: PluginCall | None) -> bool:
    console.print()
    console.print(Panel(
        f"[yellow]Action requires approval[/yellow]\n\n"
        f"[white]{plan.intent_summary}[/white]\n"
        f"[dim]Risk: {plan.estimated_risk.value.upper()}  |  Steps: {len(plan.steps)}[/dim]",
        title="PETER — Confirm", border_style="yellow",
    ))
    for i, s in enumerate(plan.steps, 1):
        console.print(f"  [dim]{i}.[/dim] [{s.plugin}] [bold]{s.action}[/bold]  {s.params}")
    console.print()
    loop = asyncio.get_running_loop()
    console.print("[yellow]Proceed? [y/N][/yellow] ", end="")
    try:
        ans = await loop.run_in_executor(None, input)
        return ans.strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def _render(result: PlanResult) -> None:
    if result.status == ExecutionStatus.CANCELLED:
        console.print(f"\n[yellow]Cancelled.[/yellow]  {result.error_summary or ''}")
        return
    if result.status == ExecutionStatus.SKIPPED:
        console.print(f"\n[blue]?[/blue]  {result.error_summary}")
        return

    t = Table(box=box.SIMPLE, show_header=True, header_style="bold dim", padding=(0, 1))
    t.add_column("#",       style="dim",  width=4)
    t.add_column("Plugin",  style="cyan", width=12)
    t.add_column("Action",  width=16)
    t.add_column("Status",  width=10)
    t.add_column("Detail",  style="dim")

    for i, s in enumerate(result.step_results, 1):
        status_str = {
            ExecutionStatus.SUCCESS:   "[green]OK[/green]",
            ExecutionStatus.FAILED:    "[red]FAIL[/red]",
            ExecutionStatus.SKIPPED:   "[dim]SKIP[/dim]",
            ExecutionStatus.CANCELLED: "[yellow]CANCEL[/yellow]",
        }.get(s.status, s.status.value)

        detail = s.error or ""
        if not detail and s.result:
            for key in ("message", "path", "workflow", "url", "track", "text"):
                if key in s.result:
                    val = str(s.result[key])
                    detail = val[:80] + ("..." if len(val) > 80 else "")
                    break
            if not detail and "files"        in s.result: detail = f"{len(s.result['files'])} file(s)"
            if not detail and "running_apps" in s.result: detail = f"{len(s.result['running_apps'])} app(s)"
            if not detail and "emails"       in s.result: detail = f"{len(s.result['emails'])} email(s)"
            if not detail and "contacts"     in s.result: detail = f"{len(s.result['contacts'])} contact(s)"
            if not detail and "tabs"         in s.result: detail = f"{len(s.result['tabs'])} tab(s)"
            if not detail and "watchers"     in s.result: detail = f"{len(s.result['watchers'])} watcher(s)"

        t.add_row(str(i), s.plugin, s.action, status_str, detail)

    color = "green" if result.steps_failed == 0 else ("yellow" if result.steps_succeeded else "red")
    console.print()
    console.print(t)
    console.print(f"  [{color}]{result.steps_succeeded}/{result.steps_total} succeeded[/{color}]"
                  f"  [dim]{result.duration_ms}ms[/dim]")

    for s in result.step_results:
        if s.status != ExecutionStatus.SUCCESS or not s.result:
            continue
        if "files" in s.result and s.result["files"]:
            console.print()
            for f in s.result["files"][:8]:
                console.print(f"  [cyan]{f['name']}[/cyan]  [dim]{f['directory']}  {f['modified']}[/dim]")
        elif "running_apps"  in s.result:
            console.print(f"\n  [dim]{', '.join(s.result['running_apps'][:20])}[/dim]")
        elif "workflows"     in s.result:
            console.print()
            for w in s.result["workflows"]:
                console.print(f"  [cyan]{w['name']}[/cyan]  [dim]{w['description']}[/dim]")
        elif "emails"        in s.result:
            console.print()
            for e in s.result["emails"][:5]:
                console.print(f"  [cyan]{e['subject'][:50]}[/cyan]  [dim]{e['from'][:30]}  {e['date'][:16]}[/dim]")
        elif "contacts"      in s.result:
            console.print()
            for c in s.result["contacts"][:8]:
                info = f"{c.get('phone','')}  {c.get('email','')}".strip()
                console.print(f"  [cyan]{c['name']}[/cyan]  [dim]{info}[/dim]")
        elif "sub_results"   in s.result:
            for sub in s.result["sub_results"]:
                sc = "green" if sub["status"] == "success" else "red"
                console.print(f"  [{sc}]{sub['status']}[/{sc}]  {sub['plugin']}.{sub['action']}"
                               + (f"  [dim]{sub['error']}[/dim]" if sub.get("error") else ""))
        elif "track"         in s.result:
            console.print(f"\n  [cyan]{s.result['track']}[/cyan]  [dim]{s.result.get('artists', '')}[/dim]")
        elif "tabs"          in s.result:
            console.print()
            for tab in s.result["tabs"][:6]:
                console.print(f"  [dim]{tab['index']}.[/dim] [cyan]{tab['title'][:50]}[/cyan]  [dim]{tab['url'][:60]}[/dim]")
        elif "text"          in s.result and s.result["text"]:
            console.print(f"\n[dim]{s.result['text'][:400]}[/dim]")
        elif "watchers"      in s.result:
            console.print()
            for w in s.result["watchers"]:
                console.print(f"  [cyan]{w['path']}[/cyan]  [dim]recursive={w['recursive']}[/dim]")
        elif s.plugin == "apps" and s.action == "open" and s.result.get("cdp_ready"):
            # Chrome opened via BrowserSession — show CDP status
            tabs = browser_session.tabs
            if tabs:
                console.print(f"\n  [green]Chrome ready[/green]  [dim]{len(tabs)} tab(s) connected[/dim]")
                for tab in tabs[:3]:
                    console.print(f"  [dim]  {tab.title[:60]}[/dim]")
            else:
                console.print(f"\n  [green]Chrome ready[/green]  [dim]CDP port 9222 active[/dim]")


def _render_plan(plan: ActionPlan) -> None:
    rc = {"low": "green", "medium": "yellow", "high": "red", "critical": "bold red"}
    r  = plan.estimated_risk.value
    lines = [
        f"[dim]Intent:[/dim]     {plan.intent_summary}",
        f"[dim]Confidence:[/dim] {plan.confidence:.0%}   "
        f"[dim]Risk:[/dim] [{rc.get(r,'white')}]{r.upper()}[/{rc.get(r,'white')}]   "
        f"[dim]Steps:[/dim] {len(plan.steps)}",
    ]
    for i, s in enumerate(plan.steps, 1):
        lines.append(f"  [dim]{i}.[/dim] [{s.plugin}] [bold]{s.action}[/bold]  {s.params}")
    console.print(Panel("\n".join(lines), border_style="dim", padding=(0, 1)))


# ── Runtime boot ──────────────────────────────────────────────────────────────

async def boot_runtime(reg) -> None:
    """
    Boot all runtime infrastructure.
    Call once before REPL / server start.
    """
    # Attach bus to all singletons
    task_manager.attach_bus(bus)
    browser_session.attach_bus(bus)
    session.attach_bus(bus)

    # Scheduler needs plugin registry to execute scheduled actions
    scheduler.attach_registry(reg)

    # Restore session
    session.load_snapshot()

    # Start browser heartbeat (non-blocking background task)
    await browser_session.start()

    # Restore persisted schedules
    await scheduler.start()

    # Announce boot
    bus.emit(SessionStarted())
    logging.getLogger("peter").info("PETER runtime booted.")


class PeterSession:
    def __init__(self):
        watcher_plugin = WatchersPlugin()
        watcher_plugin.attach_bus(bus)

        registry.register(AppsPlugin())
        registry.register(FilesPlugin())
        registry.register(WorkflowsPlugin())
        registry.register(ContactsPlugin())
        registry.register(BrowserPlugin())
        registry.register(SpotifyPlugin())
        registry.register(GmailPlugin())
        registry.register(watcher_plugin)

        self.memory = MemoryManager()
        audit       = AuditLogger()
        self.engine = IntentEngine(registry)
        self.router = ActionRouter(registry, audit, _confirm)

    async def start(self) -> None:
        await boot_runtime(registry)

        # Force engine to rebuild rule registry now that all plugins are loaded
        self.engine._schema_hash = 0
        self.engine._wf_hash = 0
        self.engine._arbitrator = None

        @bus.on(VoiceTranscribed)
        async def _on_voice(evt: VoiceTranscribed):
            console.print(f"\n[dim][voice][/dim] {evt.text}")
            await self.process(evt.text)

    async def process(self, text: str) -> None:
        console.print("\n[dim]Parsing...[/dim]")
        plan = await self.engine.parse(text)

        if plan.is_ambiguous or plan.is_empty():
            console.print(f"\n[blue]?[/blue]  {plan.clarification_needed or 'Nothing to do.'}")
            return

        _render_plan(plan)
        result = await self.router.route(plan)
        _render(result)

        self.memory.record_plan_executed(
            summary=plan.intent_summary,
            success=result.steps_failed == 0,
            app_opens=[
                s.params.get("app_name", "")
                for s in result.step_results
                if s.plugin == "apps" and s.action == "open" and s.status == ExecutionStatus.SUCCESS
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
                and s.result and s.result.get("path")
            ],
        )

    async def repl(self) -> None:
        await self.start()

        console.print(BANNER)
        console.print("[dim]Type a command. 'help' for examples. 'exit' to quit.[/dim]\n")

        ctx = session.context_for_prompt()
        if ctx:
            console.print(f"[dim]{ctx}[/dim]\n")

        loop = asyncio.get_running_loop()

        while True:
            try:
                console.print("[bold cyan]PETER>[/bold cyan] ", end="")
                try:
                    text = await loop.run_in_executor(None, input)
                except EOFError:
                    break

                text = text.strip()
                if not text:
                    continue

                # ── Built-in meta commands ────────────────────────────────────
                if text.lower() in ("exit", "quit", "q"):
                    console.print("[dim]Shutting down runtime...[/dim]")
                    bus.emit(SessionShutdown())
                    await task_manager.shutdown()
                    await browser_session.stop()
                    await registry.shutdown()
                    self.memory.shutdown()
                    console.print("[dim]Goodbye.[/dim]")
                    break

                if text.lower() == "help":
                    console.print(Panel(HELP_TEXT, title="PETER Help", border_style="dim"))
                    continue

                if text.lower() == "plugins":
                    console.print(f"[dim]Loaded:[/dim] {', '.join(registry.all_names())}")
                    continue

                if text.lower() in ("runtime status", "runtime"):
                    _render_runtime_status()
                    continue

                if text.lower() in ("task list", "tasks"):
                    tasks = task_manager.list_tasks()
                    if not tasks:
                        console.print("[dim]No background tasks.[/dim]")
                    for t in tasks:
                        state_color = "green" if t["state"] == "running" else "dim"
                        console.print(
                            f"  [{state_color}]{t['state']:10}[/{state_color}]  "
                            f"[cyan]{t['name']}[/cyan]  "
                            f"[dim]{t['kind']} runs={t['run_count']}[/dim]"
                        )
                    continue

                if text.lower().startswith("recent traces"):
                    n = 10
                    parts = text.lower().split()
                    if len(parts) == 3 and parts[2].isdigit():
                        n = int(parts[2])
                    traces = tracer.recent_traces(n)
                    for tr in traces:
                        ok = sum(1 for s in tr["spans"] if s.get("success"))
                        console.print(
                            f"  [dim]{tr['trace_id']}[/dim]  "
                            f"[cyan]{tr['summary'][:50]}[/cyan]  "
                            f"[dim]{tr['duration_ms']}ms  "
                            f"{len(tr['spans'])} spans  {ok}/{len(tr['spans'])} ok[/dim]"
                        )
                    continue

                if text.lower() == "bus status":
                    s = bus.status()
                    console.print(
                        f"  [dim]published:[/dim] {s['published']}  "
                        f"[dim]errors:[/dim] {s['handler_errors']}  "
                        f"[dim]subscribers:[/dim] {s['subscribers']}  "
                        f"[dim]dlq:[/dim] {s['dlq_size']}"
                    )
                    continue

                if text.lower() == "status":
                    snap = session.context_snapshot()
                    console.print(Panel(
                        f"[dim]Apps:[/dim] {', '.join(snap['active_apps']) or 'none'}\n"
                        f"[dim]Project:[/dim] {snap['current_project'] or 'unknown'}\n"
                        f"[dim]Tabs:[/dim] {len(snap['active_tabs'])}\n"
                        f"[dim]Tasks:[/dim] {snap['active_tasks']}\n"
                        f"[dim]Uptime:[/dim] {snap['session_age_min']} min",
                        title="PETER Status", border_style="dim",
                    ))
                    continue

                if text.lower().startswith("what was i"):
                    when = (
                        text.lower()
                        .replace("what was i doing", "")
                        .replace("what was i working on", "")
                        .strip() or "today"
                    )
                    records = self.memory.audit.what_was_i_doing(when)
                    if records:
                        console.print(f"\n[dim]Activity ({when}):[/dim]")
                        for r in records[:10]:
                            console.print(f"  [dim]{r.get('ts','')[:16]}[/dim]  {r.get('input','')}")
                    else:
                        console.print(f"[dim]No activity found for '{when}'[/dim]")
                    continue

                await self.process(text)

            except KeyboardInterrupt:
                console.print("\n[dim]Use 'exit' to quit.[/dim]")
            except Exception as e:
                console.print(f"\n[red]Error:[/red] {e}")
                logging.getLogger("peter").exception("REPL error")


def _render_runtime_status() -> None:
    snap   = session.context_snapshot()
    bus_s  = bus.status()
    t_stat = tracer.status()
    tabs   = browser_session.tabs

    browser_detail = f"connected={browser_session.connected}  tabs={len(tabs)}"
    if browser_session.active_tab:
        title = browser_session.active_tab.title
        browser_detail += f"\n  active: {title[:60]}" if title else ""

    console.print(Panel(
        f"[bold]Event Bus[/bold]\n"
        f"  published={bus_s['published']}  errors={bus_s['handler_errors']}  "
        f"subscribers={bus_s['subscribers']}  dlq={bus_s['dlq_size']}\n\n"
        f"[bold]Browser[/bold]\n"
        f"  {browser_detail}\n\n"
        f"[bold]Tasks[/bold]\n"
        f"  running={task_manager.running_count()}  total={len(task_manager.list_tasks())}\n\n"
        f"[bold]Tracer[/bold]\n"
        f"  traces={t_stat['total_traces']}  active={t_stat['active_traces']}  "
        f"avg={t_stat['avg_plan_ms']}ms\n\n"
        f"[bold]Session[/bold]\n"
        f"  project={snap['current_project'] or '?'}  "
        f"uptime={snap['session_age_min']}min  "
        f"tasks={snap['active_tasks']}",
        title="PETER Runtime Status", border_style="cyan",
    ))


async def main():
    await PeterSession().repl()


if __name__ == "__main__":
    asyncio.run(main())