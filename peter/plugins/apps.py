"""
PETER Apps Plugin — v3 (Windows)
=================================
Open, close, focus, list apps.
- Chrome launch is delegated to BrowserSession (ensures --remote-debugging-port=9222)
- All other apps launched directly via Popen
- URI fallback for Windows Store / UWP apps
- asyncio.to_thread() throughout
"""
from __future__ import annotations
import asyncio
import logging
import os
import shutil
import subprocess
import winreg
from pathlib import Path

import psutil

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.apps")

CHROME_KEYS = {"chrome", "google chrome"}

KNOWN_APPS: dict[str, str] = {
    "chrome": "chrome.exe", "google chrome": "chrome.exe",
    "firefox": "firefox.exe", "edge": "msedge.exe", "brave": "brave.exe",
    "vscode": "Code.exe", "vs code": "Code.exe", "visual studio code": "Code.exe",
    "cursor": "cursor.exe", "pycharm": "pycharm64.exe",
    "terminal": "wt.exe", "cmd": "cmd.exe",
    "powershell": "powershell.exe", "git bash": "git-bash.exe",
    "whatsapp": "WhatsApp.exe", "telegram": "Telegram.exe",
    "discord": "Discord.exe", "slack": "slack.exe",
    "teams": "Teams.exe", "zoom": "Zoom.exe",
    "notion": "Notion.exe", "obsidian": "Obsidian.exe",
    "excel": "EXCEL.EXE", "word": "WINWORD.EXE", "powerpoint": "POWERPNT.EXE",
    "notepad": "notepad.exe",
    "spotify": "Spotify.exe", "vlc": "vlc.exe",
    "explorer": "explorer.exe", "file explorer": "explorer.exe",
}

KNOWN_URI_APPS: dict[str, str] = {
    "netflix": "netflix:", "xbox": "xbox:",
    "calculator": "calculator:", "store": "ms-windows-store:",
    "photos": "ms-photos:", "mail": "outlookmail:",
    "maps": "bingmaps:", "weather": "bingweather:",
    "sticky notes": "ms-stickynotes:", "ms-settings": "ms-settings:",
    "spotify": "spotify:", "whatsapp": "whatsapp:",
}


class AppsPlugin(PeterPlugin):
    name        = "apps"
    version     = "3.0.0"
    description = "Open, close, focus, and list Windows applications."

    capabilities = [
        Capability(
            action="open",
            description="Launch an application by name",
            required_params=["app_name"],
            optional_params=["args"],
            example_phrases=["open Chrome", "launch VS Code", "start Spotify"],
            risk_level="low",
        ),
        Capability(
            action="close",
            description="Terminate a running application by name",
            required_params=["app_name"],
            example_phrases=["close Spotify", "quit Chrome", "kill Discord"],
            risk_level="medium",
        ),
        Capability(
            action="focus",
            description="Bring a running application window to the foreground",
            required_params=["app_name"],
            example_phrases=["focus VS Code", "switch to Chrome"],
            risk_level="low",
        ),
        Capability(
            action="list_running",
            description="List all currently running .exe processes",
            required_params=[],
            example_phrases=["what apps are open", "list running apps"],
            risk_level="low",
        ),
    ]

    # ── Path resolution ───────────────────────────────────────────────────────

    def _find_exe(self, exe: str) -> str | None:
        found = shutil.which(exe)
        if found:
            return found
        for base in filter(None, [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
        ]):
            for root, _, files in os.walk(base):
                if exe.lower() in (f.lower() for f in files):
                    return os.path.join(root, exe)
        try:
            key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as k:
                val, _ = winreg.QueryValueEx(k, "")
                if val and Path(val).exists():
                    return val
        except FileNotFoundError:
            pass
        return None

    def _popen(self, exe: str, args: list[str]) -> None:
        subprocess.Popen(
            [exe, *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )

    def _shell_uri(self, uri: str) -> None:
        import ctypes
        ctypes.windll.shell32.ShellExecuteW(None, "open", uri, None, None, 1)

    # ── Actions ───────────────────────────────────────────────────────────────

    async def _open(self, params: dict) -> ExecutionResult:
        name = params["app_name"]
        key  = name.lower().strip()

        # ── Chrome: always delegate to BrowserSession ──────────────────────
        if key in CHROME_KEYS:
            try:
                from peter.runtime.browser_session import browser_session
                connected = await browser_session.ensure_connected()
                if connected:
                    return ExecutionResult.ok(
                        message="Chrome is ready (debug port active)",
                        app="chrome", cdp_ready=True,
                    )
                return ExecutionResult.fail(
                    "Could not start Chrome with remote debugging. "
                    "Make sure Chrome is installed."
                )
            except Exception as e:
                return ExecutionResult.fail(f"BrowserSession error: {e}")

        # ── All other apps ─────────────────────────────────────────────────
        args = list(params.get("args") or [])

        exe_name = KNOWN_APPS.get(key)
        if exe_name:
            exe_path = await asyncio.to_thread(self._find_exe, exe_name)
            if exe_path:
                await asyncio.to_thread(self._popen, exe_path, args)
                return ExecutionResult.ok(message=f"Opened {name}", app=name, exe=exe_path)

        uri = KNOWN_URI_APPS.get(key)
        if uri:
            await asyncio.to_thread(self._shell_uri, uri)
            return ExecutionResult.ok(message=f"Opened {name}", app=name, uri=uri)

        raw      = name if name.endswith(".exe") else f"{name}.exe"
        raw_path = await asyncio.to_thread(self._find_exe, raw)
        if raw_path:
            await asyncio.to_thread(self._popen, raw_path, args)
            return ExecutionResult.ok(message=f"Opened {name}", app=name, exe=raw_path)

        return ExecutionResult.fail(
            f"Could not find '{name}'. Add it to KNOWN_APPS or KNOWN_URI_APPS."
        )

    async def _close(self, params: dict) -> ExecutionResult:
        name     = params["app_name"]
        exe_name = KNOWN_APPS.get(name.lower().strip(), f"{name}.exe")
        procs    = [
            p for p in psutil.process_iter(["pid", "name"])
            if p.info["name"].lower() == exe_name.lower()
        ]
        if not procs:
            return ExecutionResult.fail(f"{name} is not running.")
        killed = []
        for p in procs:
            try:
                p.terminate()
                killed.append(p.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return ExecutionResult.ok(message=f"Closed {name}", pids=killed)

    async def _focus(self, params: dict) -> ExecutionResult:
        name     = params["app_name"]
        exe_name = KNOWN_APPS.get(name.lower().strip(), f"{name}.exe")
        procs    = [
            p for p in psutil.process_iter(["pid", "name"])
            if p.info["name"].lower() == exe_name.lower()
        ]
        if not procs:
            return ExecutionResult.fail(f"{name} is not running.")
        try:
            import pygetwindow as gw
            title_hint = name.split(".")[0]
            wins = (
                gw.getWindowsWithTitle(title_hint)
                or gw.getWindowsWithTitle(exe_name.replace(".exe", ""))
            )
            if not wins:
                return ExecutionResult.fail(f"No window found for {name}.")
            w = wins[0]
            if w.isMinimized:
                w.restore()
            w.activate()
            return ExecutionResult.ok(message=f"Focused {name}")
        except ImportError:
            return ExecutionResult.fail("pip install pygetwindow")
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _list_running(self, _: dict) -> ExecutionResult:
        seen, apps = set(), []
        for p in psutil.process_iter(["name"]):
            n = p.info.get("name", "")
            if n and n not in seen and n.endswith(".exe"):
                seen.add(n)
                apps.append(n)
        apps.sort()
        return ExecutionResult.ok(message=f"{len(apps)} running", running_apps=apps)

    # ── Dispatch ──────────────────────────────────────────────────────────────

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        handlers = {
            "open":         self._open,
            "close":        self._close,
            "focus":        self._focus,
            "list_running": self._list_running,
        }
        h = handlers.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")