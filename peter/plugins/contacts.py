"""
PETER Contacts Plugin
======================
Local SQLite contact store. Resolves human names → phone/email
before any data reaches the AI or leaves the machine.

DB: ~/.peter/contacts.db
Actions: resolve, add, list, search, update, delete
"""
from __future__ import annotations
import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.contacts")
DB_PATH = Path.home() / ".peter" / "contacts.db"

# ── Schema ────────────────────────────────────────────────────────────────────

DDL = """
CREATE TABLE IF NOT EXISTS contacts (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT    NOT NULL,
    aliases   TEXT    NOT NULL DEFAULT '[]',  -- JSON array of alternate names
    phone     TEXT,
    email     TEXT,
    notes     TEXT,
    created   TEXT    NOT NULL DEFAULT (datetime('now')),
    updated   TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name COLLATE NOCASE);
"""


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["aliases"] = json.loads(d.get("aliases") or "[]")
    return d


# ── DB helpers (sync — called via asyncio.to_thread) ─────────────────────────

def _init_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(DDL)
    con.commit()
    return con


def _resolve_sync(con: sqlite3.Connection, name: str) -> list[dict]:
    """
    Resolve a name/alias to contacts.
    Checks: exact name match → alias match → fuzzy (LIKE) name → fuzzy alias.
    Returns a ranked list; best match first.
    """
    name_lower = name.lower().strip()
    results: list[dict] = []
    seen: set[int] = set()

    def add(rows):
        for r in rows:
            d = _row(r)
            if d["id"] not in seen:
                seen.add(d["id"])
                results.append(d)

    # 1. Exact name
    add(con.execute(
        "SELECT * FROM contacts WHERE lower(name) = ?", (name_lower,)
    ).fetchall())

    # 2. Alias exact match (scan aliases JSON)
    for row in con.execute("SELECT * FROM contacts").fetchall():
        d = _row(row)
        if d["id"] in seen:
            continue
        if any(a.lower() == name_lower for a in d["aliases"]):
            seen.add(d["id"])
            results.append(d)

    # 3. Fuzzy name (LIKE)
    add(con.execute(
        "SELECT * FROM contacts WHERE lower(name) LIKE ?", (f"%{name_lower}%",)
    ).fetchall())

    # 4. Fuzzy alias
    for row in con.execute("SELECT * FROM contacts").fetchall():
        d = _row(row)
        if d["id"] in seen:
            continue
        if any(name_lower in a.lower() for a in d["aliases"]):
            seen.add(d["id"])
            results.append(d)

    return results


def _add_sync(con: sqlite3.Connection, name: str, phone: str | None,
              email: str | None, aliases: list[str], notes: str | None) -> dict:
    cur = con.execute(
        "INSERT INTO contacts (name, aliases, phone, email, notes) VALUES (?,?,?,?,?)",
        (name, json.dumps(aliases), phone, email, notes)
    )
    con.commit()
    row = con.execute("SELECT * FROM contacts WHERE id=?", (cur.lastrowid,)).fetchone()
    return _row(row)


def _search_sync(con: sqlite3.Connection, query: str) -> list[dict]:
    q = f"%{query.lower()}%"
    rows = con.execute(
        "SELECT * FROM contacts WHERE lower(name) LIKE ? OR lower(email) LIKE ? OR lower(phone) LIKE ?",
        (q, q, q)
    ).fetchall()
    results = [_row(r) for r in rows]
    # Also check aliases
    for row in con.execute("SELECT * FROM contacts").fetchall():
        d = _row(row)
        if d in results:
            continue
        if any(query.lower() in a.lower() for a in d["aliases"]):
            results.append(d)
    return results


def _update_sync(con: sqlite3.Connection, contact_id: int, fields: dict) -> dict | None:
    allowed = {"name", "phone", "email", "notes", "aliases"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if "aliases" in updates:
        updates["aliases"] = json.dumps(updates["aliases"])
    if not updates:
        return None
    set_clause = ", ".join(f"{k}=?" for k in updates)
    set_clause += ", updated=datetime('now')"
    con.execute(
        f"UPDATE contacts SET {set_clause} WHERE id=?",
        (*updates.values(), contact_id)
    )
    con.commit()
    row = con.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    return _row(row) if row else None


def _delete_sync(con: sqlite3.Connection, contact_id: int) -> bool:
    cur = con.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
    con.commit()
    return cur.rowcount > 0


def _list_sync(con: sqlite3.Connection) -> list[dict]:
    return [_row(r) for r in con.execute(
        "SELECT * FROM contacts ORDER BY name COLLATE NOCASE"
    ).fetchall()]


# ── Plugin ────────────────────────────────────────────────────────────────────

class ContactsPlugin(PeterPlugin):
    name        = "contacts"
    version     = "1.0.0"
    description = (
        "Local contact store. Resolves names to phone/email. "
        "Contact data never leaves the machine."
    )

    capabilities = [
        Capability(
            action="resolve",
            description="Resolve a person's name to their contact details (phone, email)",
            required_params=["name"],
            example_phrases=[
                "who is Rahul", "get contact for Priya",
                "find phone number for mom",
            ],
            risk_level="low",
        ),
        Capability(
            action="add",
            description="Add a new contact",
            required_params=["name"],
            optional_params=["phone", "email", "aliases", "notes"],
            example_phrases=[
                "add contact Rahul +91-98765-43210",
                "save Priya's email priya@example.com",
            ],
            risk_level="low",
        ),
        Capability(
            action="list",
            description="List all saved contacts",
            required_params=[],
            example_phrases=["list my contacts", "show all contacts"],
            risk_level="low",
        ),
        Capability(
            action="search",
            description="Search contacts by name, email, or phone",
            required_params=["query"],
            example_phrases=["search contacts for gmail", "find contacts with +91"],
            risk_level="low",
        ),
        Capability(
            action="update",
            description="Update a contact's details",
            required_params=["contact_id"],
            optional_params=["name", "phone", "email", "aliases", "notes"],
            example_phrases=["update Rahul's phone number"],
            risk_level="low",
        ),
        Capability(
            action="delete",
            description="Delete a contact by ID",
            required_params=["contact_id"],
            example_phrases=["delete contact 3"],
            risk_level="medium",
        ),
    ]

    def __init__(self):
        self._con: sqlite3.Connection | None = None

    async def _db(self) -> sqlite3.Connection:
        if self._con is None:
            self._con = await asyncio.to_thread(_init_db, DB_PATH)
            logger.info(f"Contacts DB: {DB_PATH}")
        return self._con

    # ── Actions ───────────────────────────────────────────────────────────────

    async def _resolve(self, p: dict) -> ExecutionResult:
        con     = await self._db()
        results = await asyncio.to_thread(_resolve_sync, con, p["name"])
        if not results:
            return ExecutionResult.fail(
                f"No contact found for '{p['name']}'. "
                f"Add them with: add contact {p['name']} <phone> <email>"
            )
        best = results[0]
        return ExecutionResult.ok(
            message=f"Found {best['name']}",
            contact=best,
            all_matches=results,
            # Convenience fields for other plugins
            phone=best.get("phone"),
            email=best.get("email"),
            name=best["name"],
        )

    async def _add(self, p: dict) -> ExecutionResult:
        con     = await self._db()
        aliases = p.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [a.strip() for a in aliases.split(",") if a.strip()]
        contact = await asyncio.to_thread(
            _add_sync, con, p["name"],
            p.get("phone"), p.get("email"), aliases, p.get("notes")
        )
        return ExecutionResult.ok(
            message=f"Contact '{contact['name']}' saved (ID: {contact['id']})",
            contact=contact,
        )

    async def _list(self, _: dict) -> ExecutionResult:
        con      = await self._db()
        contacts = await asyncio.to_thread(_list_sync, con)
        return ExecutionResult.ok(
            message=f"{len(contacts)} contact(s)",
            contacts=contacts,
        )

    async def _search(self, p: dict) -> ExecutionResult:
        con     = await self._db()
        results = await asyncio.to_thread(_search_sync, con, p["query"])
        if not results:
            return ExecutionResult.fail(f"No contacts matching '{p['query']}'")
        return ExecutionResult.ok(
            message=f"{len(results)} match(es)",
            contacts=results,
        )

    async def _update(self, p: dict) -> ExecutionResult:
        con     = await self._db()
        cid     = int(p["contact_id"])
        fields  = {k: v for k, v in p.items() if k != "contact_id"}
        updated = await asyncio.to_thread(_update_sync, con, cid, fields)
        if not updated:
            return ExecutionResult.fail(f"Contact ID {cid} not found or nothing to update")
        return ExecutionResult.ok(
            message=f"Contact {cid} updated",
            contact=updated,
        )

    async def _delete(self, p: dict) -> ExecutionResult:
        con = await self._db()
        ok  = await asyncio.to_thread(_delete_sync, con, int(p["contact_id"]))
        if not ok:
            return ExecutionResult.fail(f"Contact ID {p['contact_id']} not found")
        return ExecutionResult.ok(message=f"Contact {p['contact_id']} deleted")

    # ── Dispatch ──────────────────────────────────────────────────────────────

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {
            "resolve": self._resolve, "add": self._add,
            "list": self._list,       "search": self._search,
            "update": self._update,   "delete": self._delete,
        }.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")

    async def teardown(self):
        if self._con:
            self._con.close()