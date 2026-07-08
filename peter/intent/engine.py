"""
PETER Intent Engine — v3
=========================
Natural language → ActionPlan. Nothing else.

ARCHITECTURE
============
Intent resolution is a scored arbitration pipeline, not first-match-wins.

Every candidate rule produces a (score, ActionPlan) pair.
The highest-scoring candidate wins.

Priority layers (higher = tried first, scores also boosted):

  Layer 1  EXACT  — workflow names, meta commands, exact plugin phrases
  Layer 2  DOMAIN — browser, files, contacts, spotify, gmail (before generic app rules)
  Layer 3  APP    — open/close/focus/list (generic app control)
  Layer 4  NLP    — Ollama → Claude → ambiguous fallback

Within a layer, candidates still compete by score — no rule autocancels others.

DEBUG MODE
==========
Set env var PETER_INTENT_DEBUG=1 to see:
  - all candidates considered
  - scores and why
  - winning rule
  - rejected candidates

ARCHITECTURE INVARIANTS (never break)
======================================
  - This module MUST NOT import os, subprocess, socket, any plugin, or any execution primitive.
  - It reasons. It does not act.
  - Output is always ActionPlan JSON.
"""
from __future__ import annotations
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Callable

import httpx
from pydantic import ValidationError

from peter.core.schema import (
    ActionPlan, FailurePolicy, PluginCall,
    PreferredMethod, RiskLevel,
)
from peter.plugins.base import PluginRegistry

logger = logging.getLogger("peter.intent")
DEBUG  = os.environ.get("PETER_INTENT_DEBUG", "").strip() == "1"

# ── Config ────────────────────────────────────────────────────────────────────

OLLAMA_URL          = "http://localhost:11434/api/generate"
OLLAMA_MODEL        = "mistral"
CLAUDE_URL          = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL        = "claude-sonnet-4-20250514"
CONFIDENCE_ESCALATE = 0.75
_TIMEOUTS           = httpx.Timeout(connect=3.0, read=25.0, write=5.0, pool=5.0)


# ── Candidate ─────────────────────────────────────────────────────────────────

@dataclass
class Candidate:
    score:   float
    plan:    dict          # raw plan dict — validated later
    source:  str           # rule name / "ollama" / "claude"
    layer:   int           # 1=exact, 2=domain, 3=app, 4=nlp
    reasons: list[str] = field(default_factory=list)

    def __lt__(self, other: "Candidate") -> bool:
        return self.score < other.score


def _debug_log(msg: str) -> None:
    if DEBUG:
        logger.warning(f"[INTENT DEBUG] {msg}")


# ── Plan / Step builders ──────────────────────────────────────────────────────

def _step(plugin: str, action: str, params: dict,
          risk: str = "low", timeout: int = 30,
          on_failure: str = "notify_user") -> dict:
    return {
        "plugin": plugin, "action": action, "params": params,
        "risk_level": risk, "on_failure": on_failure,
        "preferred_method": "cli", "timeout_seconds": timeout,
    }


def _plan(summary: str, steps: list[dict], conf: float = 0.93,
          risk: str = "low", confirm: bool = False,
          mode: str = "sequential") -> dict:
    return {
        "intent_summary": summary, "confidence": conf,
        "requires_confirmation": confirm, "estimated_risk": risk,
        "execution_mode": mode, "is_ambiguous": False,
        "clarification_needed": None, "steps": steps,
    }


# ── Rule definition ───────────────────────────────────────────────────────────

@dataclass
class Rule:
    name:    str
    pattern: re.Pattern
    builder: Callable[[re.Match], dict | None]
    layer:   int    # 1=exact, 2=domain, 3=app
    base_score: float = 0.93

    def match(self, text: str) -> Candidate | None:
        m = self.pattern.match(text.strip())
        if not m:
            return None
        plan = self.builder(m)
        if plan is None:
            return None
        # Layer bonus: exact rules beat domain beat app
        layer_bonus = {1: 0.06, 2: 0.03, 3: 0.0}.get(self.layer, 0.0)
        return Candidate(
            score=self.base_score + layer_bonus,
            plan=plan,
            source=self.name,
            layer=self.layer,
            reasons=[f"rule:{self.name} layer:{self.layer}"],
        )


# ── Rule registry ─────────────────────────────────────────────────────────────

class RuleRegistry:
    """
    All rules live here. Order within the list does NOT matter —
    all are evaluated and the highest-scoring candidate wins.
    Layer assignment determines base score boost.
    """

    def __init__(self, workflow_names: list[str] | None = None):
        self._rules: list[Rule] = []
        self._build_rules(workflow_names or [])

    def register(self, rule: Rule) -> None:
        self._rules.append(rule)

    def _build_rules(self, workflow_names: list[str]) -> None:

        # ── LAYER 1: Exact workflow names ──────────────────────────────────────
        # Dynamically generated from the workflow registry — highest priority.
        for wf_name in workflow_names:
            # closure over wf_name
            def _wf_builder(m, name=wf_name):
                return _plan(f"Run workflow: {name}",
                             [_step("workflows", "run", {"workflow_name": name})],
                             conf=0.99)
            self._rules.append(Rule(
                name=f"workflow:{wf_name}",
                pattern=re.compile(r"^" + re.escape(wf_name) + r"$", re.I),
                builder=_wf_builder,
                layer=1,
                base_score=0.99,
            ))

        # ── LAYER 1: Explicit workflow trigger ─────────────────────────────────
        self._rules.append(Rule(
            name="workflow:run_named",
            pattern=re.compile(
                r"^(?:run|execute|start|do)\s+(?:workflow\s+)?(.+)$", re.I
            ),
            builder=lambda m: _plan(
                f"Run workflow: {m[1]}",
                [_step("workflows", "run", {"workflow_name": m[1].strip()})],
                conf=0.95,
            ),
            layer=1,
            base_score=0.95,
        ))

        self._rules.append(Rule(
            name="workflow:list",
            pattern=re.compile(
                r"^(?:list|show)\s+(?:all\s+)?workflows?$", re.I
            ),
            builder=lambda m: _plan(
                "List workflows",
                [_step("workflows", "list", {})],
                conf=0.99,
            ),
            layer=1,
            base_score=0.99,
        ))

        # ── LAYER 2: Browser ───────────────────────────────────────────────────

        # URL patterns — very specific, high confidence
        _url_re = re.compile(
            r"^(?:go to|open|navigate to|visit|take me to)\s+"
            r"((?:https?://)?[\w\-]+(?:\.[\w\-]+)+(?:/\S*)?)"
            r"(?:\s+in\s+(?:a\s+)?new\s+tab)?$",
            re.I,
        )
        def _url_builder(m: re.Match) -> dict:
            url     = m.group(1)
            new_tab = "new tab" in m.group(0).lower()
            if not url.startswith(("http://", "https://")):
                url = f"https://{url}"
            return _plan(
                f"Open {url}",
                [_step("browser", "open_url", {"url": url, "new_tab": new_tab})],
                conf=0.98,
            )
        self._rules.append(Rule(
            name="browser:open_url", pattern=_url_re,
            builder=_url_builder, layer=2, base_score=0.98,
        ))

        # Google search
        self._rules.append(Rule(
            name="browser:search_google",
            pattern=re.compile(
                r"^(?:search\s+(?:google\s+)?(?:for\s+)?|google\s+(?:for\s+)?)(.+)$", re.I
            ),
            builder=lambda m: _plan(
                f"Google: {m[1]}",
                [_step("browser", "search_google", {"query": m[1].strip()})],
                conf=0.97,
            ),
            layer=2, base_score=0.97,
        ))

        # What page / current tab
        self._rules.append(Rule(
            name="browser:current_page",
            pattern=re.compile(
                r"^(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?(?:page|tab|url|site)"
                r"|what\s+(?:page|site|tab)\s+am\s+i\s+on"
                r"|current\s+(?:url|page|tab)"
                r"|where\s+am\s+i).*$",
                re.I,
            ),
            builder=lambda m: _plan(
                "Get current URL",
                [_step("browser", "get_current_url", {})],
                conf=0.98,
            ),
            layer=2, base_score=0.98,
        ))

        # List tabs
        self._rules.append(Rule(
            name="browser:list_tabs",
            pattern=re.compile(
                r"^(?:list|show)\s+(?:(?:all|open)\s+)?tabs?$", re.I
            ),
            builder=lambda m: _plan(
                "List open tabs",
                [_step("browser", "list_tabs", {})],
                conf=0.99,
            ),
            layer=2, base_score=0.99,
        ))

        # New tab
        self._rules.append(Rule(
            name="browser:new_tab",
            pattern=re.compile(
                r"^(?:open\s+)?(?:a\s+)?new\s+tab(?:\s+in\s+chrome)?$", re.I
            ),
            builder=lambda m: _plan(
                "Open new tab",
                [_step("browser", "new_tab", {})],
                conf=0.99,
            ),
            layer=2, base_score=0.99,
        ))

        # Close tab
        self._rules.append(Rule(
            name="browser:close_tab",
            pattern=re.compile(
                r"^close\s+(?:this\s+|current\s+)?tab$", re.I
            ),
            builder=lambda m: _plan(
                "Close current tab",
                [_step("browser", "close_tab", {}, risk="medium")],
                conf=0.99, risk="medium",
            ),
            layer=2, base_score=0.99,
        ))

        # Get page text
        self._rules.append(Rule(
            name="browser:get_page_text",
            pattern=re.compile(
                r"^(?:read|get|extract|show)\s+(?:the\s+)?(?:page\s+text|text\s+(?:from|on)"
                r"(?:\s+this|\s+current)?\s+(?:page|tab)|this\s+page)$",
                re.I,
            ),
            builder=lambda m: _plan(
                "Extract page text",
                [_step("browser", "get_page_text", {})],
                conf=0.97,
            ),
            layer=2, base_score=0.97,
        ))

        # ── LAYER 2: Files ─────────────────────────────────────────────────────

        # "show recent files" — must beat apps.focus("recent files")
        self._rules.append(Rule(
            name="files:list_recent",
            pattern=re.compile(
                r"^(?:show|list|get|display)?\s*recent\s+files?"
                r"|what\s+(?:did\s+)?i\s+(?:work(?:ed)?\s+on|had\s+open)(?:\s+recently)?"
                r"|recently\s+(?:opened|modified|changed|used)\s+files?"
                r"|files?\s+(?:i\s+)?(?:worked\s+on|modified|opened)\s+recently$",
                re.I,
            ),
            builder=lambda m: _plan(
                "List recent files",
                [_step("files", "list_recent", {"days": 7, "max_results": 10}, timeout=30)],
                conf=0.98,
            ),
            layer=2, base_score=0.98,
        ))

        # Search/find file
        self._rules.append(Rule(
            name="files:search",
            pattern=re.compile(
                r"^(?:find|search(?:\s+for)?|locate|where(?:'s|\s+is))\s+(.+)$", re.I
            ),
            builder=lambda m: _plan(
                f"Search: {m[1]}",
                [_step("files", "search",
                       {"query": m[1].strip(), "max_results": 8}, timeout=30)],
                conf=0.95,
            ),
            layer=2, base_score=0.95,
        ))

        # ── LAYER 2: Contacts ──────────────────────────────────────────────────

        # add contact <name> [phone] [email]
        _contact_add_re = re.compile(
            r"^(?:add|save|create|new)\s+contact\s+"
            r"(?P<name>[\w\s]+?)"
            r"(?:\s+(?P<phone>\+?[\d\s\-]{7,15}))?"
            r"(?:\s+(?P<email>[\w.\-]+@[\w.\-]+\.\w+))?$",
            re.I,
        )
        def _contact_add_builder(m: re.Match) -> dict:
            params: dict = {"name": m.group("name").strip()}
            if m.group("phone"):
                params["phone"] = m.group("phone").strip()
            if m.group("email"):
                params["email"] = m.group("email").strip()
            return _plan(
                f"Add contact: {params['name']}",
                [_step("contacts", "add", params)],
                conf=0.97,
            )
        self._rules.append(Rule(
            name="contacts:add", pattern=_contact_add_re,
            builder=_contact_add_builder, layer=2, base_score=0.97,
        ))

        # list contacts
        self._rules.append(Rule(
            name="contacts:list",
            pattern=re.compile(
                r"^(?:list|show|display)\s+(?:all\s+|my\s+)?contacts?$", re.I
            ),
            builder=lambda m: _plan(
                "List contacts",
                [_step("contacts", "list", {})],
                conf=0.99,
            ),
            layer=2, base_score=0.99,
        ))

        # find / search contact
        self._rules.append(Rule(
            name="contacts:search",
            pattern=re.compile(
                r"^(?:find|search|look\s+up|get|resolve)\s+"
                r"(?:contact\s+(?:for\s+)?|number\s+(?:for\s+)?|phone\s+(?:for\s+)?)?"
                r"(?P<query>.+)$",
                re.I,
            ),
            builder=lambda m: (
                _plan(
                    f"Find contact: {m.group('query')}",
                    [_step("contacts", "resolve", {"name": m.group("query").strip()})],
                    conf=0.95,
                )
                # Only fire if "contact" keyword present or query looks like a name
                if re.search(r"\bcontact\b", m.group(0), re.I)
                   or not re.search(r"\b(file|app|tab|song|email|workflow)\b", m.group(0), re.I)
                else None
            ),
            layer=2, base_score=0.94,
        ))

        # ── LAYER 2: Spotify ───────────────────────────────────────────────────

        self._rules.append(Rule(
            name="spotify:play_query",
            pattern=re.compile(
                r"^play\s+(?:some\s+)?(?!chrome|vscode|spotify|discord|slack|whatsapp|terminal|notepad|netflix|brave|edge|firefox)(.+)$",
                re.I,
            ),
            builder=lambda m: _plan(
                f"Play: {m[1]}",
                [_step("spotify", "search_and_play", {"query": m[1].strip()})],
                conf=0.92,
            ),
            layer=2, base_score=0.92,
        ))

        self._rules.append(Rule(
            name="spotify:pause",
            pattern=re.compile(r"^(?:pause|stop)\s+(?:music|spotify|song|playback)?$", re.I),
            builder=lambda m: _plan("Pause Spotify", [_step("spotify", "pause", {})], conf=0.98),
            layer=2, base_score=0.98,
        ))

        self._rules.append(Rule(
            name="spotify:next",
            pattern=re.compile(r"^(?:next|skip)\s*(?:song|track)?$", re.I),
            builder=lambda m: _plan("Next track", [_step("spotify", "next", {})], conf=0.98),
            layer=2, base_score=0.98,
        ))

        self._rules.append(Rule(
            name="spotify:previous",
            pattern=re.compile(
                r"^(?:previous|prev|back|last)\s*(?:song|track)?$", re.I
            ),
            builder=lambda m: _plan("Previous track", [_step("spotify", "previous", {})], conf=0.98),
            layer=2, base_score=0.98,
        ))

        self._rules.append(Rule(
            name="spotify:volume",
            pattern=re.compile(
                r"^(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})%?$", re.I
            ),
            builder=lambda m: _plan(
                f"Volume {m[1]}%",
                [_step("spotify", "set_volume", {"volume": int(m[1])})],
                conf=0.98,
            ),
            layer=2, base_score=0.98,
        ))

        self._rules.append(Rule(
            name="spotify:current",
            pattern=re.compile(
                r"^(?:what(?:'s|\s+is)\s+(?:playing|this\s+song)"
                r"|current\s+(?:song|track|music)"
                r"|what\s+song\s+is\s+(?:this|playing)).*$",
                re.I,
            ),
            builder=lambda m: _plan(
                "Get current track",
                [_step("spotify", "get_current_track", {})],
                conf=0.98,
            ),
            layer=2, base_score=0.98,
        ))

        # ── LAYER 2: Gmail ─────────────────────────────────────────────────────

        self._rules.append(Rule(
            name="gmail:list_inbox",
            pattern=re.compile(
                r"^(?:check|show|list|get|open|read)\s+(?:my\s+)?(?:emails?|inbox|mail)$",
                re.I,
            ),
            builder=lambda m: _plan(
                "Check inbox",
                [_step("gmail", "list_inbox", {"max_results": 10})],
                conf=0.98,
            ),
            layer=2, base_score=0.98,
        ))

        self._rules.append(Rule(
            name="gmail:search",
            pattern=re.compile(
                r"^(?:search|find)\s+(?:emails?\s+)?(?:for\s+)?(?:emails?\s+)?(?:from\s+|about\s+)?(.+)$",
                re.I,
            ),
            builder=lambda m: (
                _plan(
                    f"Search emails: {m[1]}",
                    [_step("gmail", "search_emails", {"query": m[1].strip()})],
                    conf=0.95,
                )
                if re.search(r"\b(email|mail|inbox|message|from|subject)\b", m.group(0), re.I)
                else None
            ),
            layer=2, base_score=0.94,
        ))

        # ── LAYER 3: Apps (generic — must be BELOW all domain rules) ──────────

        self._rules.append(Rule(
            name="apps:open",
            pattern=re.compile(
                r"^(?:open|launch|start)\s+(?!tab|new\s+tab)(.+)$", re.I
            ),
            builder=lambda m: _plan(
                f"Open {m[1]}",
                [_step("apps", "open", {"app_name": m[1].strip()})],
                conf=0.90,
            ),
            layer=3, base_score=0.90,
        ))

        self._rules.append(Rule(
            name="apps:close",
            pattern=re.compile(
                r"^(?:close|quit|kill|exit)\s+(.+)$", re.I
            ),
            builder=lambda m: _plan(
                f"Close {m[1]}",
                [_step("apps", "close", {"app_name": m[1].strip()}, risk="medium")],
                conf=0.93, risk="medium",
            ),
            layer=3, base_score=0.93,
        ))

        self._rules.append(Rule(
            name="apps:focus",
            pattern=re.compile(
                r"^(?:focus|switch\s+to|bring\s+up|show)\s+"
                r"(?!(?:recent\s+files?|tabs?|contacts?|emails?|workflows?))(.+)$",
                re.I,
            ),
            builder=lambda m: _plan(
                f"Focus {m[1]}",
                [_step("apps", "focus", {"app_name": m[1].strip()})],
                conf=0.90,
            ),
            layer=3, base_score=0.90,
        ))

        self._rules.append(Rule(
            name="apps:list_running",
            pattern=re.compile(
                r"^(?:what(?:'s|\s+is)\s+(?:open|running)"
                r"|list\s+(?:(?:running|open)\s+)?apps?"
                r"|show\s+(?:running|open)\s+apps?).*$",
                re.I,
            ),
            builder=lambda m: _plan(
                "List running apps",
                [_step("apps", "list_running", {})],
                conf=0.97,
            ),
            layer=3, base_score=0.97,
        ))

    def all_rules(self) -> list[Rule]:
        return self._rules


# ── Arbitration ───────────────────────────────────────────────────────────────

class IntentArbitrator:
    """
    Evaluates all rules against the input.
    Returns the highest-scoring Candidate (or None).
    """

    def __init__(self, rules: list[Rule]):
        self._rules = rules

    def resolve(self, text: str) -> Candidate | None:
        candidates: list[Candidate] = []

        for rule in self._rules:
            c = rule.match(text)
            if c is not None:
                candidates.append(c)
                _debug_log(
                    f"  MATCH  {rule.name:40s}  score={c.score:.3f}  layer={c.layer}"
                )
            else:
                _debug_log(f"  miss   {rule.name}")

        if not candidates:
            _debug_log("  → NO CANDIDATES — falling through to NLP")
            return None

        candidates.sort(key=lambda c: c.score, reverse=True)
        winner = candidates[0]

        if DEBUG:
            _debug_log(f"  → WINNER: {winner.source}  score={winner.score:.3f}")
            for c in candidates[1:]:
                _debug_log(f"  → REJECTED: {c.source}  score={c.score:.3f}")

        return winner


# ── HTTP helpers ──────────────────────────────────────────────────────────────

async def _call_ollama(prompt: str, system: str) -> str | None:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUTS) as c:
            r = await c.post(OLLAMA_URL, json={
                "model": OLLAMA_MODEL, "prompt": prompt,
                "system": system, "stream": False,
                "options": {"temperature": 0.1},
            })
            r.raise_for_status()
            return r.json().get("response", "").strip() or None
    except httpx.ConnectError:
        return None
    except Exception as e:
        logger.debug(f"Ollama: {e}")
        return None


async def _call_claude(prompt: str, system: str) -> str | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        logger.debug("ANTHROPIC_API_KEY not set — skipping Claude")
        return None
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUTS) as c:
            r = await c.post(
                CLAUDE_URL,
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                json={
                    "model": CLAUDE_MODEL, "max_tokens": 1000,
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            r.raise_for_status()
            return r.json()["content"][0]["text"].strip() or None
    except Exception as e:
        logger.debug(f"Claude: {e}")
        return None


def _extract_json(text: str) -> dict | None:
    text = re.sub(r"```(?:json)?\s*", "", text).strip().rstrip("`").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            pass
    return None


# ── System prompt (hash-cached) ───────────────────────────────────────────────

def _build_system_prompt(schemas: list[dict]) -> str:
    return f"""You are PETER's Intent Engine. Convert natural language into a structured ActionPlan JSON object.

Available plugins and actions:
{json.dumps(schemas, indent=2)}

Output rules:
1. Output ONLY valid JSON. No prose, no markdown fences, no explanation.
2. Only use plugins and actions listed above. Never invent plugins.
3. If intent is ambiguous or missing required params, set is_ambiguous=true and clarification_needed.
4. Set confidence 0.0-1.0 based on how clearly you understood the intent.
5. send_email / send_message: risk_level="high", requires_confirmation=true.
6. File delete: risk_level="high", requires_confirmation=true.
7. open/search/list/focus/browse: risk_level="low", requires_confirmation=false.
8. move/rename/close: risk_level="medium", requires_confirmation=false.
9. For browser navigation (URLs, searches), always use plugin="browser".
10. For file operations, always use plugin="files".
11. For contacts, always use plugin="contacts".
12. For music, always use plugin="spotify".

ActionPlan schema:
{{"raw_input":"...","intent_summary":"...","confidence":0.0-1.0,"requires_confirmation":bool,"estimated_risk":"low|medium|high|critical","execution_mode":"sequential|parallel","is_ambiguous":bool,"clarification_needed":null,"steps":[{{"plugin":"...","action":"...","params":{{}},"risk_level":"low|medium|high|critical","on_failure":"notify_user|skip_step|abort_plan|use_fallback","preferred_method":"api|cli|ipc|browser","timeout_seconds":30}}]}}

Output ONLY the JSON for the user's input."""


# ── Intent Engine ─────────────────────────────────────────────────────────────

class IntentEngine:
    """
    Converts user input → ActionPlan.
    Zero execution capability. No side effects.

    Resolution order:
      1. Rule arbitration (all rules scored, highest wins)
      2. Ollama NLP (local)
      3. Claude NLP (cloud)
      4. Ambiguous plan
    """

    def __init__(self, registry: PluginRegistry):
        self._registry       = registry
        self._arbitrator:    IntentArbitrator | None = None
        self._system_prompt: str | None  = None
        self._schema_hash:   int         = 0
        self._wf_hash:       int         = 0

    def _get_workflow_names(self) -> list[str]:
        wf_plugin = self._registry.get("workflows")
        if not wf_plugin:
            return []
        schema = wf_plugin.get_schema()
        return schema.get("available_workflows", [])

    def _rebuild_if_needed(self) -> None:
        schemas    = self._registry.all_schemas()
        wf_names   = self._get_workflow_names()
        curr_hash  = hash(json.dumps(schemas, sort_keys=True))
        wf_hash    = hash(tuple(wf_names))

        if (self._arbitrator is None
                or curr_hash != self._schema_hash
                or wf_hash   != self._wf_hash):
            self._arbitrator    = IntentArbitrator(
                RuleRegistry(wf_names).all_rules()
            )
            self._system_prompt = _build_system_prompt(schemas)
            self._schema_hash   = curr_hash
            self._wf_hash       = wf_hash
            _debug_log(f"Rule registry rebuilt: {len(self._arbitrator._rules)} rules, "
                       f"{len(wf_names)} workflow rules")

    async def parse(self, user_input: str) -> ActionPlan:
        user_input = user_input.strip()
        self._rebuild_if_needed()

        _debug_log(f"=== Parsing: '{user_input}' ===")

        # ── Tier 1: Rule arbitration ──────────────────────────────────────────
        candidate = self._arbitrator.resolve(user_input)  # type: ignore[union-attr]
        if candidate:
            _debug_log(f"Rule resolved: {candidate.source} score={candidate.score:.3f}")
            return self._build(user_input, candidate.plan)

        # ── Tier 2: Ollama ────────────────────────────────────────────────────
        raw: dict | None = None
        text = await _call_ollama(user_input, self._system_prompt)  # type: ignore[arg-type]
        if text:
            raw = _extract_json(text)
            if raw and raw.get("confidence", 0) < CONFIDENCE_ESCALATE:
                _debug_log(f"Ollama low confidence ({raw.get('confidence', 0):.0%}) → escalating")
                raw = None

        # ── Tier 3: Claude ────────────────────────────────────────────────────
        if raw is None:
            text = await _call_claude(user_input, self._system_prompt)  # type: ignore[arg-type]
            if text:
                raw = _extract_json(text)

        if raw:
            return self._build(user_input, raw)

        # ── Tier 4: Ambiguous ─────────────────────────────────────────────────
        _debug_log("Falling through to ambiguous")
        return ActionPlan(
            raw_input=user_input,
            intent_summary="Could not understand this request",
            confidence=0.0, steps=[],
            is_ambiguous=True,
            clarification_needed=(
                "I couldn't understand that. Try: 'go to youtube.com', "
                "'play lofi music', 'find my resume', 'list contacts', "
                "'open chrome', or 'start coding'."
            ),
        )

    def _build(self, user_input: str, raw: dict) -> ActionPlan:
        raw["raw_input"] = user_input
        steps: list[PluginCall] = []

        for s in raw.get("steps", []):
            plugin = s.get("plugin", "")
            action = s.get("action", "")
            params = s.get("params", {})

            v = self._registry.validate_call(plugin, action, params)
            if not v.valid:
                logger.warning(f"Skipping invalid step [{plugin}.{action}]: {v.errors}")
                continue

            try:
                steps.append(PluginCall(
                    plugin=plugin, action=action, params=params,
                    risk_level=RiskLevel(s.get("risk_level", "low")),
                    on_failure=FailurePolicy(s.get("on_failure", "notify_user")),
                    preferred_method=PreferredMethod(s.get("preferred_method", "cli")),
                    timeout_seconds=int(s.get("timeout_seconds", 30)),
                    fallback=s.get("fallback"),
                ))
            except Exception as e:
                logger.warning(f"Could not build PluginCall: {e}")

        raw["steps"] = steps

        try:
            plan = ActionPlan(**{
                k: v for k, v in raw.items()
                if k in ActionPlan.model_fields
            })
        except (ValidationError, Exception) as e:
            logger.error(f"ActionPlan build failed: {e}")
            return ActionPlan(
                raw_input=user_input,
                intent_summary="Failed to build action plan",
                confidence=0.0, steps=[],
                is_ambiguous=True,
                clarification_needed="Something went wrong. Please try again.",
            )

        from peter.core.schema import RISK_ORDER
        if RISK_ORDER.index(plan.highest_risk()) >= RISK_ORDER.index(RiskLevel.HIGH):
            plan.requires_confirmation = True

        return plan