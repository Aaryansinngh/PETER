"""
PETER Files Plugin — v2 (Windows)
===================================
Find, open, move, rename, copy, safe-delete files.
- asyncio.to_thread() throughout
- Smarter search: scores matches, doesn't just walk
- User dir aliases ("desktop", "downloads", etc.)
"""
from __future__ import annotations
import asyncio
import logging
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger = logging.getLogger("peter.plugins.files")


def _user_dirs() -> dict[str, Path]:
    h = Path.home()
    dirs = {
        "home": h, "desktop": h / "Desktop",
        "documents": h / "Documents", "downloads": h / "Downloads",
        "pictures": h / "Pictures", "music": h / "Music",
        "videos": h / "Videos", "onedrive": h / "OneDrive",
        "projects": h / "projects", "code": h / "code", "dev": h / "dev",
    }
    return {k: v for k, v in dirs.items() if k in ("home",) or True}


USER_DIRS = _user_dirs()
DEFAULT_SEARCH_DIRS = ["documents", "desktop", "downloads", "onedrive", "projects"]
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".cache",
             "Windows", "Program Files", "Program Files (x86)"}


def _score(fname: str, query: str) -> int:
    """Simple relevance score: higher = better match."""
    fl, ql = fname.lower(), query.lower()
    words  = ql.split()
    if fl == ql:                          return 100
    if fl.startswith(ql):                 return 80
    if all(w in fl for w in words):       return 60
    if any(w in fl for w in words):       return 30
    return 0


def _search_sync(
    query: str,
    roots: list[Path],
    extension: str | None = None,
    days: int | None = None,
    max_results: int = 10,
) -> list[dict]:
    cutoff = (datetime.now() - timedelta(days=days)).timestamp() if days else None
    if extension and not extension.startswith("."):
        extension = f".{extension}"

    hits: list[tuple[int, dict]] = []

    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".")
            ]
            for fname in filenames:
                fp = Path(dirpath) / fname
                if extension and fp.suffix.lower() != extension.lower():
                    continue
                if cutoff:
                    try:
                        if fp.stat().st_mtime < cutoff:
                            continue
                    except OSError:
                        continue
                score = _score(fname, query) if query else 50
                if score == 0:
                    continue
                try:
                    st = fp.stat()
                    hits.append((score, {
                        "path":      str(fp),
                        "name":      fname,
                        "size_kb":   round(st.st_size / 1024, 1),
                        "modified":  datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "directory": str(fp.parent),
                        "score":     score,
                    }))
                except OSError:
                    pass

                if len(hits) >= max_results * 5:
                    break

    hits.sort(key=lambda x: (-x[0], x[1]["modified"]), reverse=False)
    hits.sort(key=lambda x: x[0], reverse=True)
    return [h for _, h in hits[:max_results]]


class FilesPlugin(PeterPlugin):
    name        = "files"
    version     = "2.0.0"
    description = "Find, open, move, rename, copy, and manage files on Windows."

    capabilities = [
        Capability(
            action="search",
            description="Search for files by name or extension in user directories",
            required_params=["query"],
            optional_params=["directory", "extension", "days_recent", "max_results"],
            example_phrases=[
                "find the ML assignment PDF", "search for resume",
                "find Python files modified this week",
            ],
            risk_level="low",
        ),
        Capability(
            action="open",
            description="Open a file with its default application",
            required_params=["path"],
            example_phrases=["open report.pdf"],
            risk_level="low",
        ),
        Capability(
            action="move",
            description="Move a file to a new location",
            required_params=["source", "destination"],
            example_phrases=["move resume to Desktop"],
            risk_level="medium",
        ),
        Capability(
            action="rename",
            description="Rename a file",
            required_params=["path", "new_name"],
            example_phrases=["rename report.docx to final_report.docx"],
            risk_level="medium",
        ),
        Capability(
            action="copy",
            description="Copy a file to a new location",
            required_params=["source", "destination"],
            example_phrases=["copy resume to Desktop"],
            risk_level="low",
        ),
        Capability(
            action="delete",
            description="Move a file to the Recycle Bin",
            required_params=["path"],
            example_phrases=["delete temp.txt"],
            risk_level="high",
        ),
        Capability(
            action="list_recent",
            description="List recently modified files",
            required_params=[],
            optional_params=["days", "extension", "max_results"],
            example_phrases=["what files did I work on recently", "show recent Python files"],
            risk_level="low",
        ),
        Capability(
            action="get_path",
            description="Resolve a file description to an absolute path",
            required_params=["description"],
            optional_params=["extension"],
            example_phrases=["where is the ML assignment", "path to my resume"],
            risk_level="low",
        ),
    ]

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _roots(self, directory: str | None) -> list[Path]:
        if not directory:
            return [USER_DIRS[k] for k in DEFAULT_SEARCH_DIRS if k in USER_DIRS]
        k = directory.lower().strip()
        if k in USER_DIRS:
            return [USER_DIRS[k]]
        p = Path(directory)
        return [p] if p.exists() else [Path.home()]

    def _resolve(self, s: str) -> Path | None:
        p = Path(s).expanduser()
        if p.exists():
            return p
        hits = _search_sync(p.name, [Path.home()], max_results=1)
        return Path(hits[0]["path"]) if hits else None

    def _dest(self, dest_str: str, src_name: str) -> Path:
        k = dest_str.lower().strip()
        if k in USER_DIRS:
            return USER_DIRS[k] / src_name
        p = Path(dest_str).expanduser()
        return p / src_name if p.is_dir() else p

    # ── Actions ───────────────────────────────────────────────────────────────

    async def _search(self, p: dict) -> ExecutionResult:
        roots   = self._roots(p.get("directory"))
        results = await asyncio.to_thread(
            _search_sync, p["query"], roots,
            p.get("extension"), p.get("days_recent"), int(p.get("max_results", 10))
        )
        if not results:
            return ExecutionResult.fail(f"No files found for '{p['query']}'")
        return ExecutionResult.ok(
            message=f"Found {len(results)} file(s)",
            files=results, best_match=results[0],
        )

    async def _open(self, p: dict) -> ExecutionResult:
        path = self._resolve(p["path"])
        if not path:
            return ExecutionResult.fail(f"File not found: '{p['path']}'")
        try:
            os.startfile(str(path))
            return ExecutionResult.ok(message=f"Opened {path.name}", path=str(path))
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _move(self, p: dict) -> ExecutionResult:
        src = self._resolve(p["source"])
        if not src:
            return ExecutionResult.fail(f"Source not found: '{p['source']}'")
        dest = self._dest(p["destination"], src.name)
        try:
            shutil.move(str(src), str(dest))
            return ExecutionResult.ok(
                message=f"Moved '{src.name}' to {dest.parent}",
                source=str(src), destination=str(dest),
            )
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _rename(self, p: dict) -> ExecutionResult:
        path = self._resolve(p["path"])
        if not path:
            return ExecutionResult.fail(f"File not found: '{p['path']}'")
        new = path.parent / p["new_name"]
        if new.exists():
            return ExecutionResult.fail(f"'{p['new_name']}' already exists.")
        try:
            path.rename(new)
            return ExecutionResult.ok(
                message=f"Renamed to '{p['new_name']}'",
                old_path=str(path), new_path=str(new),
            )
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _copy(self, p: dict) -> ExecutionResult:
        src = self._resolve(p["source"])
        if not src:
            return ExecutionResult.fail(f"Source not found: '{p['source']}'")
        dest = self._dest(p["destination"], src.name)
        try:
            shutil.copy2(str(src), str(dest))
            return ExecutionResult.ok(
                message=f"Copied '{src.name}' to {dest.parent}",
                source=str(src), destination=str(dest),
            )
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _delete(self, p: dict) -> ExecutionResult:
        path = self._resolve(p["path"])
        if not path:
            return ExecutionResult.fail(f"File not found: '{p['path']}'")
        try:
            from send2trash import send2trash
            await asyncio.to_thread(send2trash, str(path))
            return ExecutionResult.ok(message=f"'{path.name}' moved to Recycle Bin")
        except ImportError:
            return ExecutionResult.fail("Run: pip install send2trash")
        except Exception as e:
            return ExecutionResult.fail(str(e))

    async def _list_recent(self, p: dict) -> ExecutionResult:
        roots   = self._roots(None)
        results = await asyncio.to_thread(
            _search_sync, "", roots,
            p.get("extension"), int(p.get("days", 7)), int(p.get("max_results", 15))
        )
        return ExecutionResult.ok(message=f"{len(results)} recent files", files=results)

    async def _get_path(self, p: dict) -> ExecutionResult:
        roots   = self._roots(None)
        results = await asyncio.to_thread(
            _search_sync, p["description"], roots, p.get("extension"), None, 5
        )
        if not results:
            return ExecutionResult.fail(f"Could not locate '{p['description']}'")
        return ExecutionResult.ok(
            message=f"Best match: {results[0]['name']}",
            resolved_path=results[0]["path"], candidates=results,
        )

    # ── Dispatch ──────────────────────────────────────────────────────────────

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        handlers = {
            "search": self._search, "open": self._open,
            "move": self._move, "rename": self._rename,
            "copy": self._copy, "delete": self._delete,
            "list_recent": self._list_recent, "get_path": self._get_path,
        }
        h = handlers.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")