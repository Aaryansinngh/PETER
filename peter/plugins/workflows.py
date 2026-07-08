"""
PETER Workflows Plugin — v2
============================
Named, user-extensible multi-step workflows.
Workflows are stored as step lists; the executor expands them.
User workflows persist in ~/.peter/workflows.json.
"""
from __future__ import annotations
import json
import logging
from pathlib import Path

from peter.plugins.base import Capability, ExecutionResult, PeterPlugin

logger        = logging.getLogger("peter.plugins.workflows")
WORKFLOWS_FILE = Path.home() / ".peter" / "workflows.json"

BUILTIN: dict[str, dict] = {
    "start coding": {
        "description": "Open VS Code and Terminal",
        "steps": [
            {"plugin": "apps", "action": "open", "params": {"app_name": "vscode"}},
            {"plugin": "apps", "action": "open", "params": {"app_name": "terminal"}},
        ],
    },
    "research mode": {
        "description": "Open Chrome, close Discord and Spotify",
        "steps": [
            {"plugin": "apps", "action": "open",  "params": {"app_name": "chrome"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "discord"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "spotify"}},
        ],
    },
    "resume work": {
        "description": "Open VS Code and show recent files",
        "steps": [
            {"plugin": "apps",  "action": "open",        "params": {"app_name": "vscode"}},
            {"plugin": "files", "action": "list_recent", "params": {"days": 3, "max_results": 5}},
        ],
    },
    "focus mode": {
        "description": "Close all comms, open Notion",
        "steps": [
            {"plugin": "apps", "action": "close", "params": {"app_name": "discord"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "slack"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "whatsapp"}},
            {"plugin": "apps", "action": "open",  "params": {"app_name": "notion"}},
        ],
    },
    "morning setup": {
        "description": "Open Chrome, VS Code, show recent documents",
        "steps": [
            {"plugin": "apps",  "action": "open",        "params": {"app_name": "chrome"}},
            {"plugin": "apps",  "action": "open",        "params": {"app_name": "vscode"}},
            {"plugin": "files", "action": "list_recent", "params": {"days": 1, "max_results": 5}},
        ],
    },
    "shutdown apps": {
        "description": "Close all common apps",
        "steps": [
            {"plugin": "apps", "action": "close", "params": {"app_name": "chrome"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "vscode"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "spotify"}},
            {"plugin": "apps", "action": "close", "params": {"app_name": "discord"}},
        ],
    },
}


class WorkflowsPlugin(PeterPlugin):
    name        = "workflows"
    version     = "2.0.0"
    description = "Execute named multi-step workflows. User-extensible."

    capabilities = [
        Capability(
            action="run",
            description="Execute a named workflow",
            required_params=["workflow_name"],
            example_phrases=[
                "start coding", "research mode", "resume work",
                "focus mode", "morning setup",
            ],
            risk_level="low",
        ),
        Capability(
            action="list",
            description="List all available workflows",
            required_params=[],
            example_phrases=["what workflows are available", "list workflows"],
            risk_level="low",
        ),
        Capability(
            action="create",
            description="Create and save a new named workflow",
            required_params=["workflow_name", "steps"],
            optional_params=["description"],
            example_phrases=["create a workflow called deep work"],
            risk_level="low",
        ),
        Capability(
            action="delete",
            description="Delete a user-defined workflow",
            required_params=["workflow_name"],
            example_phrases=["delete workflow deep work"],
            risk_level="medium",
        ),
    ]

    def __init__(self):
        self._workflows: dict[str, dict] = dict(BUILTIN)
        self._load()

    def _load(self):
        if WORKFLOWS_FILE.exists():
            try:
                data = json.loads(WORKFLOWS_FILE.read_text(encoding="utf-8"))
                self._workflows.update(data)
                logger.info(f"Loaded {len(data)} user workflow(s)")
            except Exception as e:
                logger.warning(f"Failed to load workflows: {e}")

    def _save(self):
        WORKFLOWS_FILE.parent.mkdir(parents=True, exist_ok=True)
        user = {k: v for k, v in self._workflows.items() if k not in BUILTIN}
        WORKFLOWS_FILE.write_text(json.dumps(user, indent=2), encoding="utf-8")

    def _resolve(self, name: str) -> tuple[str, dict] | None:
        """Resolve name with fuzzy matching."""
        name = name.lower().strip()
        if name in self._workflows:
            return name, self._workflows[name]
        matches = [k for k in self._workflows if name in k or k in name]
        if len(matches) == 1:
            return matches[0], self._workflows[matches[0]]
        return None

    def get_schema(self) -> dict:
        schema = super().get_schema()
        schema["available_workflows"] = list(self._workflows.keys())
        return schema

    async def _run(self, p: dict) -> ExecutionResult:
        match = self._resolve(p["workflow_name"])
        if not match:
            return ExecutionResult.fail(
                f"No workflow '{p['workflow_name']}'. Available: {list(self._workflows)}"
            )
        name, wf = match
        return ExecutionResult.ok(
            message=f"Workflow '{name}': {wf['description']}",
            workflow_name=name,
            description=wf["description"],
            steps=wf["steps"],
        )

    async def _list(self, _: dict) -> ExecutionResult:
        items = [
            {"name": k, "description": v.get("description", ""), "steps": len(v.get("steps", []))}
            for k, v in self._workflows.items()
        ]
        return ExecutionResult.ok(message=f"{len(items)} workflows", workflows=items)

    async def _create(self, p: dict) -> ExecutionResult:
        name  = p["workflow_name"].lower().strip()
        steps = p.get("steps")
        if not steps or not isinstance(steps, list):
            return ExecutionResult.fail("'steps' must be a non-empty list")
        self._workflows[name] = {
            "description": p.get("description", f"Custom: {name}"),
            "steps": steps,
        }
        self._save()
        return ExecutionResult.ok(message=f"Workflow '{name}' saved ({len(steps)} steps)")

    async def _delete(self, p: dict) -> ExecutionResult:
        name = p["workflow_name"].lower().strip()
        if name in BUILTIN:
            return ExecutionResult.fail(f"Cannot delete built-in workflow '{name}'")
        if name not in self._workflows:
            return ExecutionResult.fail(f"No workflow '{name}'")
        del self._workflows[name]
        self._save()
        return ExecutionResult.ok(message=f"Workflow '{name}' deleted")

    async def execute(self, action: str, params: dict) -> ExecutionResult:
        h = {"run": self._run, "list": self._list,
             "create": self._create, "delete": self._delete}.get(action)
        return await h(params) if h else ExecutionResult.fail(f"Unknown action '{action}'")