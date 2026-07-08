"""
PETER Plugin Base — v2
=======================
Self-describing, validated plugin contracts.
The AI loads schemas at startup — it can only generate
actions that plugins explicitly declare.
"""
from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any
import logging

logger = logging.getLogger("peter.plugins")


@dataclass
class Capability:
    action:          str
    description:     str
    required_params: list[str]
    optional_params: list[str]  = field(default_factory=list)
    example_phrases: list[str]  = field(default_factory=list)
    risk_level:      str        = "low"


@dataclass
class ExecutionResult:
    success: bool
    data:    dict[str, Any] = field(default_factory=dict)
    error:   str | None     = None
    message: str            = ""

    @classmethod
    def ok(cls, message: str = "", **data: Any) -> "ExecutionResult":
        return cls(success=True, data=data, message=message)

    @classmethod
    def fail(cls, error: str, message: str = "") -> "ExecutionResult":
        return cls(success=False, error=error, message=message or error)


@dataclass
class ValidationResult:
    valid:    bool
    errors:   list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def ok(cls) -> "ValidationResult":
        return cls(valid=True)

    @classmethod
    def fail(cls, *errors: str) -> "ValidationResult":
        return cls(valid=False, errors=list(errors))


class PeterPlugin(ABC):
    name:             str              = ""
    version:          str              = "1.0.0"
    description:      str              = ""
    preferred_method: str              = "cli"
    capabilities:     list[Capability] = []

    def get_schema(self) -> dict:
        return {
            "plugin":           self.name,
            "version":          self.version,
            "description":      self.description,
            "preferred_method": self.preferred_method,
            "actions": [
                {
                    "action":          c.action,
                    "description":     c.description,
                    "required_params": c.required_params,
                    "optional_params": c.optional_params,
                    "risk_level":      c.risk_level,
                    "example_phrases": c.example_phrases,
                }
                for c in self.capabilities
            ],
        }

    def validate(self, action: str, params: dict) -> ValidationResult:
        cap = next((c for c in self.capabilities if c.action == action), None)
        if not cap:
            available = [c.action for c in self.capabilities]
            return ValidationResult.fail(
                f"Plugin '{self.name}' has no action '{action}'. Available: {available}"
            )
        missing = [p for p in cap.required_params if p not in params]
        if missing:
            return ValidationResult.fail(f"Missing required params: {missing}")
        return ValidationResult.ok()

    @abstractmethod
    async def execute(self, action: str, params: dict) -> ExecutionResult: ...

    async def teardown(self) -> None:
        pass


class PluginRegistry:
    def __init__(self):
        self._plugins: dict[str, PeterPlugin] = {}

    def register(self, plugin: PeterPlugin) -> None:
        logger.info(f"Registered plugin: {plugin.name} v{plugin.version}")
        self._plugins[plugin.name] = plugin

    def get(self, name: str) -> PeterPlugin | None:
        return self._plugins.get(name)

    def all_schemas(self) -> list[dict]:
        return [p.get_schema() for p in self._plugins.values()]

    def all_names(self) -> list[str]:
        return list(self._plugins.keys())

    def validate_call(self, plugin: str, action: str, params: dict) -> ValidationResult:
        p = self.get(plugin)
        if not p:
            return ValidationResult.fail(
                f"No plugin '{plugin}'. Registered: {self.all_names()}"
            )
        return p.validate(action, params)

    async def execute(self, plugin: str, action: str, params: dict) -> ExecutionResult:
        p = self.get(plugin)
        if not p:
            return ExecutionResult.fail(f"Plugin '{plugin}' not found")
        try:
            return await p.execute(action, params)
        except Exception as e:
            logger.exception(f"Plugin '{plugin}' raised during execute")
            return ExecutionResult.fail(str(e))

    async def shutdown(self) -> None:
        for p in self._plugins.values():
            try:
                await p.teardown()
            except Exception:
                pass


registry = PluginRegistry()