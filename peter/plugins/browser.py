"""
PETER Browser Plugin — v2 (Chrome CDP via BrowserSession)
===========================================================
All CDP lifecycle management (launch, reconnect, heartbeat, tab cache)
is now owned by BrowserSession (peter/runtime/browser_session.py).

This plugin is a thin action layer. It:
  - Calls browser_session.ensure_connected() before every action
  - Delegates all tab/navigation operations to BrowserSession
  - Never touches raw httpx CDP calls or Chrome process management

Actions: open_url, search_google, new_tab, close_tab,
         get_current_url, get_page_text, list_tabs, focus_tab
"""
from __future__ import annotations
import logging
from urllib.parse import quote_plus

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin
from peter.runtime.browser_session import browser_session

logger = logging.getLogger("peter.plugins.browser")

_NOT_READY = (
    "Chrome is not running in debug mode. "
    "Say 'open chrome' first — PETER will launch it with the debug port automatically."
)


async def _ensure() -> bool:
    """Ensure BrowserSession is connected. Returns False if unavailable."""
    return await browser_session.ensure_connected()


class BrowserPlugin(PeterPlugin):
    name        = "browser"
    version     = "2.0.0"
    description = (
        "Control Chrome via BrowserSession (CDP). "
        "Say 'open chrome' first if Chrome isn't running."
    )

    capabilities = [
        Capability(
            action="open_url",
            description="Navigate to a URL in Chrome (new tab or current)",
            required_params=["url"],
            optional_params=["new_tab"],
            example_phrases=["go to youtube.com", "open github.com", "navigate to google.com"],
            risk_level="low",
        ),
        Capability(
            action="search_google",
            description="Search Google with a query",
            required_params=["query"],
            optional_params=["new_tab"],
            example_phrases=["search google for python tutorials", "google best laptops 2025"],
            risk_level="low",
        ),
        Capability(
            action="new_tab",
            description="Open a new Chrome tab",
            required_params=[],
            optional_params=["url"],
            example_phrases=["open new tab", "new tab"],
            risk_level="low",
        ),
        Capability(
            action="close_tab",
            description="Close the current or a specific Chrome tab",
            required_params=[],
            optional_params=["tab_index"],
            example_phrases=["close this tab", "close current tab"],
            risk_level="medium",
        ),
        Capability(
            action="get_current_url",
            description="Get the URL of the active Chrome tab",
            required_params=[],
            example_phrases=["what page am I on", "current url", "what tab is open"],
            risk_level="low",
        ),
        Capability(
            action="get_page_text",
            description="Extract visible text from the current Chrome tab",
            required_params=[],
            optional_params=["max_chars"],
            example_phrases=["read this page", "get text from current tab"],
            risk_level="low",
        ),
        Capability(
            action="list_tabs",
            description="List all open Chrome tabs",
            required_params=[],
            example_phrases=["list open tabs", "what tabs are open", "show chrome tabs"],
            risk_level="low",
        ),
        Capability(
            action="focus_tab",
            description="Switch to a Chrome tab by index or title",
            required_params=[],
            optional_params=["tab_index", "title_contains"],
            example_phrases=["switch to gmail tab", "focus youtube tab"],
            risk_level="low",
        ),
    ]

    # ── Actions ───────────────────────────────────────────────────────────────

    async def _open_url(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        url = p["url"]
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail("No Chrome tabs found.")

        if p.get("new_tab", False):
            tab = await browser_session.new_tab(url)
            if not tab:
                return ExecutionResult.fail("Failed to open new tab.")
            return ExecutionResult.ok(
                message=f"Opened {url} in new tab",
                url=url, tab_id=tab.tab_id,
            )

        ok = await browser_session.navigate(url)
        tab = browser_session.active_tab
        return ExecutionResult.ok(
            message=f"Navigated to {url}",
            url=url, tab_id=tab.tab_id if tab else "",
        )

    async def _search_google(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        query = p["query"]
        url   = f"https://www.google.com/search?q={quote_plus(query)}"

        if p.get("new_tab", False):
            tab = await browser_session.new_tab(url)
            if not tab:
                return ExecutionResult.fail("Failed to open new tab.")
        else:
            await browser_session.navigate(url)

        return ExecutionResult.ok(
            message=f"Searching Google for '{query}'",
            query=query, url=url,
        )

    async def _new_tab_action(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        url = p.get("url", "about:blank")
        if url != "about:blank" and not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        tab = await browser_session.new_tab(url)
        if not tab:
            return ExecutionResult.fail("Failed to open new tab.")
        return ExecutionResult.ok(
            message="New tab opened",
            tab_id=tab.tab_id, url=url,
        )

    async def _close_tab_action(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail("No Chrome tabs found.")

        idx = int(p.get("tab_index", 0))
        if idx >= len(tabs):
            return ExecutionResult.fail(
                f"Tab index {idx} out of range (have {len(tabs)} tabs)."
            )

        tab = tabs[idx]
        ok  = await browser_session.close_tab(tab.tab_id)
        if not ok:
            return ExecutionResult.fail(f"Failed to close tab {idx}.")
        return ExecutionResult.ok(message=f"Closed tab: {tab.title or tab.tab_id}")

    async def _get_current_url(self, _: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail("No Chrome tabs found.")

        tab = tabs[0]
        return ExecutionResult.ok(
            message=f"Current tab: {tab.title or 'Unknown'}",
            url=tab.url, title=tab.title,
        )

    async def _get_page_text(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail("No Chrome tabs found.")

        try:
            text    = await browser_session.get_page_text(tabs[0].tab_id)
            max_c   = int(p.get("max_chars", 3000))
            trimmed = text[:max_c] + ("..." if len(text) > max_c else "")
            return ExecutionResult.ok(
                message=f"Extracted {len(text)} chars",
                text=trimmed, url=tabs[0].url,
            )
        except Exception as e:
            return ExecutionResult.fail(f"Could not extract page text: {e}")

    async def _list_tabs(self, _: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail(
                "No Chrome tabs found or Chrome not in debug mode."
            )

        items = [
            {"index": i, "title": t.title, "url": t.url, "id": t.tab_id}
            for i, t in enumerate(tabs)
        ]
        return ExecutionResult.ok(message=f"{len(items)} tab(s) open", tabs=items)

    async def _focus_tab(self, p: dict) -> ExecutionResult:
        if not await _ensure():
            return ExecutionResult.fail(_NOT_READY)

        tabs = await browser_session.get_tabs()
        if not tabs:
            return ExecutionResult.fail("No Chrome tabs found.")

        target = None
        if "tab_index" in p:
            idx = int(p["tab_index"])
            if idx < len(tabs):
                target = tabs[idx]
        elif "title_contains" in p:
            kw = p["title_contains"].lower()
            target = next((t for t in tabs if kw in t.title.lower()), None)

        if not target:
            return ExecutionResult.fail("Could not find the requested tab.")

        ok = await browser_session.focus_tab(target.tab_id)
        if not ok:
            return ExecutionResult.fail(f"Failed to focus tab: {target.title}")
        return ExecutionResult.ok(message=f"Focused: {target.title or target.tab_id}")

    # ── Dispatch ──────────────────────────────────────────────────────────────

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {
            "open_url":        self._open_url,
            "search_google":   self._search_google,
            "new_tab":         self._new_tab_action,
            "close_tab":       self._close_tab_action,
            "get_current_url": self._get_current_url,
            "get_page_text":   self._get_page_text,
            "list_tabs":       self._list_tabs,
            "focus_tab":       self._focus_tab,
        }.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")