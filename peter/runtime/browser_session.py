"""
PETER Browser Session Manager
==============================
Persistent Chrome CDP infrastructure.

Responsibilities
----------------
- Detect whether Chrome is running with --remote-debugging-port=9222
- If not: relaunch Chrome safely with debug port
- Maintain live tab list
- Heartbeat loop (reconnect on disconnect)
- Emit BrowserConnected / BrowserDisconnected / BrowserTabChanged to event bus
- Provide a clean async API used by BrowserPlugin instead of raw HTTP

This replaces the ad-hoc CDP calls scattered in browser.py.
BrowserPlugin should call BrowserSession, not raw httpx.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("peter.runtime.browser")

CDP_BASE   = "http://localhost:9222"
HEARTBEAT  = 5.0          # seconds between liveness checks
CONNECT_TO = httpx.Timeout(connect=2.0, read=8.0, write=4.0, pool=4.0)


@dataclass
class TabInfo:
    tab_id: str
    url:    str
    title:  str
    ws_url: str

    def as_dict(self) -> dict:
        return {"id": self.tab_id, "url": self.url, "title": self.title}


class BrowserSession:
    """
    Singleton persistent browser session manager.
    Access via module-level `browser_session`.
    """

    def __init__(self):
        self._connected:  bool            = False
        self._tabs:       list[TabInfo]   = []
        self._active_tab: TabInfo | None  = None
        self._heartbeat_task: asyncio.Task | None = None
        self._bus = None

    def attach_bus(self, bus) -> None:
        self._bus = bus

    # ── Public API ────────────────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def tabs(self) -> list[TabInfo]:
        return list(self._tabs)

    @property
    def active_tab(self) -> TabInfo | None:
        return self._active_tab

    async def ensure_connected(self) -> bool:
        """
        Guarantee a live CDP session.
        Returns True if connected (possibly after relaunch).
        """
        if await self._probe():
            if not self._connected:
                await self._on_connected()
            return True

        # Try relaunch
        launched = await self._relaunch_chrome()
        if not launched:
            return False

        # Wait up to 8s for Chrome to expose CDP
        for _ in range(16):
            await asyncio.sleep(0.5)
            if await self._probe():
                await self._on_connected()
                return True

        logger.error("Browser: Chrome launched but CDP never became available")
        return False

    async def get_tabs(self) -> list[TabInfo]:
        """Return current tabs, refreshing from CDP."""
        await self._refresh_tabs()
        return list(self._tabs)

    async def navigate(self, url: str, tab_id: str | None = None) -> bool:
        tab = self._resolve_tab(tab_id)
        if not tab:
            return False
        return await self._send(tab.tab_id, "Page.navigate", {"url": url})

    async def new_tab(self, url: str = "about:blank") -> TabInfo | None:
        try:
            async with httpx.AsyncClient(timeout=CONNECT_TO) as c:
                from urllib.parse import quote_plus
                r = await c.get(f"{CDP_BASE}/json/new?{quote_plus(url)}")
                r.raise_for_status()
                data = r.json()
                tab = TabInfo(
                    tab_id=data["id"], url=data.get("url", url),
                    title=data.get("title", ""), ws_url=data.get("webSocketDebuggerUrl", ""),
                )
                self._tabs.insert(0, tab)
                return tab
        except Exception as e:
            logger.error(f"Browser: new_tab failed: {e}")
            return None

    async def close_tab(self, tab_id: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=CONNECT_TO) as c:
                await c.get(f"{CDP_BASE}/json/close/{tab_id}")
            self._tabs = [t for t in self._tabs if t.tab_id != tab_id]
            return True
        except Exception as e:
            logger.error(f"Browser: close_tab failed: {e}")
            return False

    async def get_page_text(self, tab_id: str | None = None) -> str:
        tab = self._resolve_tab(tab_id)
        if not tab:
            return ""
        result = await self._send(tab.tab_id, "Runtime.evaluate", {
            "expression": "document.body.innerText",
            "returnByValue": True,
        })
        return (result or {}).get("result", {}).get("value", "")

    async def focus_tab(self, tab_id: str) -> bool:
        return bool(await self._send(tab_id, "Target.activateTarget", {"targetId": tab_id}))

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Start the heartbeat loop. Call once at runtime boot."""
        if self._heartbeat_task and not self._heartbeat_task.done():
            return
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name="peter:browser_heartbeat"
        )
        logger.info("BrowserSession: heartbeat started")

    async def stop(self) -> None:
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
        self._connected = False

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        while True:
            try:
                alive = await self._probe()
                if alive and not self._connected:
                    await self._on_connected()
                elif not alive and self._connected:
                    await self._on_disconnected("heartbeat: CDP unreachable")
            except Exception as e:
                logger.debug(f"Browser heartbeat error: {e}")
            await asyncio.sleep(HEARTBEAT)

    async def _probe(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(connect=1.5, read=3.0, write=2.0, pool=2.0)) as c:
                r = await c.get(f"{CDP_BASE}/json/version")
                return r.status_code == 200
        except Exception:
            return False

    async def _on_connected(self) -> None:
        self._connected = True
        await self._refresh_tabs()
        from peter.runtime.events import BrowserConnected
        if self._bus:
            self._bus.emit(BrowserConnected(port=9222, tab_count=len(self._tabs)))
        logger.info(f"BrowserSession: connected ({len(self._tabs)} tab(s))")

    async def _on_disconnected(self, reason: str) -> None:
        self._connected = False
        self._tabs = []
        self._active_tab = None
        from peter.runtime.events import BrowserDisconnected
        if self._bus:
            self._bus.emit(BrowserDisconnected(reason=reason))
        logger.warning(f"BrowserSession: disconnected — {reason}")

    async def _refresh_tabs(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=CONNECT_TO) as c:
                r = await c.get(f"{CDP_BASE}/json")
                r.raise_for_status()
                raw = [t for t in r.json() if t.get("type") == "page"]
                prev_ids = {t.tab_id for t in self._tabs}
                self._tabs = [
                    TabInfo(
                        tab_id=t["id"], url=t.get("url", ""),
                        title=t.get("title", ""),
                        ws_url=t.get("webSocketDebuggerUrl", ""),
                    )
                    for t in raw
                ]
                if self._tabs:
                    new_active = self._tabs[0]
                    if not self._active_tab or new_active.tab_id != self._active_tab.tab_id:
                        self._active_tab = new_active
                        from peter.runtime.events import BrowserTabChanged
                        if self._bus:
                            self._bus.emit(BrowserTabChanged(
                                tab_id=new_active.tab_id,
                                url=new_active.url,
                                title=new_active.title,
                            ))
        except Exception as e:
            logger.debug(f"Browser: tab refresh failed: {e}")

    async def _relaunch_chrome(self) -> bool:
        """
        Find Chrome executable and relaunch with --remote-debugging-port=9222.
        Preserves existing user profile.
        """
        chrome_exe = self._find_chrome()
        if not chrome_exe:
            logger.error("BrowserSession: Chrome not found — cannot auto-launch")
            return False

        profile = self._chrome_profile()
        args = [
            chrome_exe,
            "--remote-debugging-port=9222",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if profile:
            args.append(f"--profile-directory={profile}")

        try:
            await asyncio.to_thread(self._popen, args)
            logger.info(f"BrowserSession: launched Chrome with CDP: {chrome_exe}")
            return True
        except Exception as e:
            logger.error(f"BrowserSession: Chrome launch failed: {e}")
            return False

    def _popen(self, args: list[str]) -> None:
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )

    def _find_chrome(self) -> str | None:
        candidates = [
            shutil.which("chrome"),
            shutil.which("google-chrome"),
        ]
        env_paths = [
            os.path.join(os.environ.get("PROGRAMFILES", ""), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
        ]
        for p in candidates + env_paths:
            if p and Path(p).exists():
                return p
        return None

    def _chrome_profile(self) -> str | None:
        ls = (
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google" / "Chrome" / "User Data" / "Local State"
        )
        if not ls.exists():
            return None
        try:
            data  = json.loads(ls.read_text(encoding="utf-8"))
            prefs = data.get("profile", {})
            last  = prefs.get("last_active_profiles") or []
            return last[0] if last else prefs.get("last_used")
        except Exception:
            return None

    def _resolve_tab(self, tab_id: str | None) -> TabInfo | None:
        if not self._tabs:
            return None
        if tab_id:
            return next((t for t in self._tabs if t.tab_id == tab_id), None)
        return self._active_tab or self._tabs[0]

    async def _send(self, tab_id: str, method: str, params: dict | None = None) -> dict | None:
        tab = next((t for t in self._tabs if t.tab_id == tab_id), None)
        if not tab or not tab.ws_url:
            return None
        try:
            import websockets
            async with websockets.connect(tab.ws_url) as ws:
                msg = json.dumps({"id": 1, "method": method, "params": params or {}})
                await ws.send(msg)
                while True:
                    raw  = await asyncio.wait_for(ws.recv(), timeout=8)
                    data = json.loads(raw)
                    if data.get("id") == 1:
                        return data.get("result", {})
        except Exception as e:
            logger.debug(f"Browser._send {method}: {e}")
            return None


# ── Singleton ─────────────────────────────────────────────────────────────────
browser_session = BrowserSession()