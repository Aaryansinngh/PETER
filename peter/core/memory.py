"""
PETER Session Memory & Context — v1
=====================================
Layer 1 — Session context (in-memory, ephemeral)
  - Active apps, last 5 plans, current working dir
  - Cleared on restart

Layer 2 — User context (SQLite, persisted)
  - Contact aliases, file access history, workflow patterns
  - Preferred apps per task type

Layer 3 — Semantic memory (opt-in, keyword vector search over audit log)
  - "What was I working on last Tuesday?" → scans audit.jsonl
  - No external embedding model needed for basic queries
"""
from __future__ import annotations
import json
import logging
import sqlite3
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger   = logging.getLogger("peter.memory")
DB_PATH  = Path.home() / ".peter" / "memory.db"
AUDIT_FILE = Path.home() / ".peter" / "logs" / "audit.jsonl"

DDL = """
CREATE TABLE IF NOT EXISTS file_access (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    path      TEXT NOT NULL,
    name      TEXT NOT NULL,
    accessed  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_file_access_path ON file_access(path);
CREATE INDEX IF NOT EXISTS idx_file_access_time ON file_access(accessed);

CREATE TABLE IF NOT EXISTS app_usage (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    app_name TEXT NOT NULL,
    count    INTEGER DEFAULT 1,
    last_used TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_app_name ON app_usage(app_name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS workflow_usage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_name TEXT NOT NULL,
    count         INTEGER DEFAULT 1,
    last_used     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wf_name ON workflow_usage(workflow_name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS user_prefs (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


# ── DB helpers ────────────────────────────────────────────────────────────────

def _init_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(DDL)
    con.commit()
    return con


# ── Layer 1: Session Context (in-memory) ─────────────────────────────────────

class SessionContext:
    def __init__(self, max_history: int = 5):
        self.started_at:   datetime             = datetime.now()
        self.active_apps:  set[str]             = set()
        self.recent_plans: deque                = deque(maxlen=max_history)
        self.cwd:          Path                 = Path.home()
        self.last_result:  dict[str, Any] | None = None
        self.last_files:   list[dict]           = []

    def record_plan(self, plan_summary: str, success: bool) -> None:
        self.recent_plans.append({
            "ts":      datetime.now().isoformat(),
            "summary": plan_summary,
            "ok":      success,
        })

    def record_app_open(self, app: str) -> None:
        self.active_apps.add(app.lower())

    def record_app_close(self, app: str) -> None:
        self.active_apps.discard(app.lower())

    def as_dict(self) -> dict:
        return {
            "session_started": self.started_at.isoformat(),
            "active_apps":     sorted(self.active_apps),
            "recent_plans":    list(self.recent_plans),
            "cwd":             str(self.cwd),
        }


# ── Layer 2: Persistent User Context ─────────────────────────────────────────

class UserContext:
    def __init__(self):
        self._con: sqlite3.Connection | None = None

    def _db(self) -> sqlite3.Connection:
        if not self._con:
            self._con = _init_db()
        return self._con

    # File access history
    def record_file_access(self, path: str) -> None:
        name = Path(path).name
        con  = self._db()
        con.execute(
            "INSERT INTO file_access (path, name) VALUES (?, ?)", (path, name)
        )
        con.commit()

    def recent_files(self, days: int = 7, limit: int = 15) -> list[dict]:
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        con    = self._db()
        rows   = con.execute(
            "SELECT path, name, accessed FROM file_access "
            "WHERE accessed > ? ORDER BY accessed DESC LIMIT ?",
            (cutoff, limit)
        ).fetchall()
        return [dict(r) for r in rows]

    # App usage stats
    def record_app_usage(self, app: str) -> None:
        con = self._db()
        con.execute("""
            INSERT INTO app_usage (app_name, count, last_used)
            VALUES (?, 1, datetime('now'))
            ON CONFLICT(app_name) DO UPDATE
            SET count = count + 1, last_used = datetime('now')
        """, (app.lower(),))
        con.commit()

    def top_apps(self, limit: int = 5) -> list[dict]:
        con  = self._db()
        rows = con.execute(
            "SELECT app_name, count, last_used FROM app_usage "
            "ORDER BY count DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # Workflow usage
    def record_workflow_usage(self, name: str) -> None:
        con = self._db()
        con.execute("""
            INSERT INTO workflow_usage (workflow_name, count, last_used)
            VALUES (?, 1, datetime('now'))
            ON CONFLICT(workflow_name) DO UPDATE
            SET count = count + 1, last_used = datetime('now')
        """, (name.lower(),))
        con.commit()

    def top_workflows(self, limit: int = 5) -> list[dict]:
        con  = self._db()
        rows = con.execute(
            "SELECT workflow_name, count, last_used FROM workflow_usage "
            "ORDER BY count DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # User preferences
    def set_pref(self, key: str, value: Any) -> None:
        con = self._db()
        con.execute("""
            INSERT INTO user_prefs (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = ?, updated = datetime('now')
        """, (key, json.dumps(value), json.dumps(value)))
        con.commit()

    def get_pref(self, key: str, default: Any = None) -> Any:
        con = self._db()
        row = con.execute(
            "SELECT value FROM user_prefs WHERE key = ?", (key,)
        ).fetchone()
        if row:
            return json.loads(row["value"])
        return default

    def close(self) -> None:
        if self._con:
            self._con.close()


# ── Layer 3: Audit Log Search ─────────────────────────────────────────────────

class AuditSearcher:
    """
    Keyword search over the JSONL audit log.
    "What was I working on last Tuesday?" → scans events near that date.
    """

    def search(
        self,
        query:      str | None = None,
        event_type: str | None = None,
        since:      datetime | None = None,
        until:      datetime | None = None,
        limit:      int = 20,
    ) -> list[dict]:
        if not AUDIT_FILE.exists():
            return []

        results: list[dict] = []
        kw = query.lower().split() if query else []

        with open(AUDIT_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Time filter
                ts = rec.get("ts", "")
                if since or until:
                    try:
                        dt = datetime.fromisoformat(ts)
                        if since and dt < since:
                            continue
                        if until and dt > until:
                            continue
                    except ValueError:
                        continue

                # Event type filter
                if event_type and rec.get("event") != event_type:
                    continue

                # Keyword filter
                if kw:
                    haystack = json.dumps(rec).lower()
                    if not all(w in haystack for w in kw):
                        continue

                results.append(rec)

        # Return most recent first
        results.sort(key=lambda r: r.get("ts", ""), reverse=True)
        return results[:limit]

    def what_was_i_doing(self, when: str) -> list[dict]:
        """
        Natural language time query: 'yesterday', 'last tuesday', 'this morning', etc.
        Returns PLAN_RECEIVED events near that time.
        """
        now   = datetime.now()
        since = None
        until = None
        when  = when.lower().strip()

        if "yesterday" in when:
            d     = now - timedelta(days=1)
            since = d.replace(hour=0, minute=0, second=0)
            until = d.replace(hour=23, minute=59, second=59)
        elif "today" in when or "this morning" in when or "tonight" in when:
            since = now.replace(hour=0, minute=0, second=0)
            until = now
        elif "last week" in when:
            since = now - timedelta(weeks=1)
            until = now
        else:
            # Try day-of-week: "last tuesday"
            days  = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]
            for i, day in enumerate(days):
                if day in when:
                    diff = (now.weekday() - i) % 7 or 7
                    d    = now - timedelta(days=diff)
                    since = d.replace(hour=0, minute=0, second=0)
                    until = d.replace(hour=23, minute=59, second=59)
                    break

        return self.search(event_type="PLAN_RECEIVED", since=since, until=until, limit=20)


# ── Unified Memory Manager ────────────────────────────────────────────────────

class MemoryManager:
    """
    Single entry point for all memory operations.
    Passed into the session and used by the engine + executor.
    """

    def __init__(self):
        self.session = SessionContext()
        self.user    = UserContext()
        self.audit   = AuditSearcher()

    def context_for_prompt(self) -> str:
        """
        Returns a short context string injected into the AI system prompt
        to make PETER context-aware without bloating the prompt.
        """
        parts = []

        apps = sorted(self.session.active_apps)
        if apps:
            parts.append(f"Currently open apps: {', '.join(apps)}")

        top = self.user.top_apps(3)
        if top:
            names = [r["app_name"] for r in top]
            parts.append(f"Frequently used: {', '.join(names)}")

        recent = self.session.recent_plans
        if recent:
            last = list(recent)[-1]
            parts.append(f"Last action: {last['summary']}")

        return "\n".join(parts) if parts else ""

    def record_plan_executed(self, summary: str, success: bool,
                              app_opens: list[str], workflow: str | None,
                              files_accessed: list[str]) -> None:
        self.session.record_plan(summary, success)
        for a in app_opens:
            self.session.record_app_open(a)
            self.user.record_app_usage(a)
        if workflow:
            self.user.record_workflow_usage(workflow)
        for f in files_accessed:
            self.user.record_file_access(f)

    def shutdown(self) -> None:
        self.user.close()