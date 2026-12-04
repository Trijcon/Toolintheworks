"""Tool registry: handlers with declarations.

A Tool wraps a handler function with the metadata the fleet needs to run
it safely in a distributed pool:

- ``validate``: called before the handler runs; return an error string (or
  raise ValueError) to fail the job permanently with a clear message.
- ``max_concurrency``: per-tool limit (0 = unlimited). The pool enforces it
  with a per-tool semaphore, so a slow browser tool can't starve cheap API
  tools.
- ``requires``: resource tags (e.g. ``"browser"``) for scheduling; the
  worker runner uses them to decide which machines can run which tools.
"""

from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class Tool:
    """One registered automation capability."""

    name: str
    handler: Callable
    validate: Callable | None = None  # (payload: dict) -> error str | None
    max_concurrency: int = 0
    requires: tuple = ()

    def __post_init__(self):
        if not self.name:
            raise ValueError("Tool.name must not be empty.")
        if not callable(self.handler):
            raise ValueError(f"Tool {self.name!r}: handler must be callable.")
        if self.validate is not None and not callable(self.validate):
            raise ValueError(f"Tool {self.name!r}: validate must be callable or None.")
        if self.max_concurrency < 0:
            raise ValueError(f"Tool {self.name!r}: max_concurrency must be >= 0.")

    def validate_payload(self, payload: dict) -> str | None:
        """Return an error string when the payload is invalid, else None."""
        if self.validate is None:
            return None
        try:
            return self.validate(payload)
        except ValueError as exc:
            return str(exc)


class ToolRegistry:
    """Named collection of Tools."""

    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool {tool.name!r} already registered.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def handlers(self) -> dict[str, Callable]:
        """Plain {name: handler} mapping, compatible with WorkerPool."""
        return {name: tool.handler for name, tool in self._tools.items()}


def load_tools(spec: str):
    """Load tools from a ``module:attribute`` string (e.g. ``roblox.jobs:TOOLS``).

    Accepts a ToolRegistry, a dict of plain handlers, or a dict of Tool
    objects (normalized into a registry). Returns (handlers_dict,
    registry_or_None).
    """
    import importlib

    module_name, _, attr = spec.partition(":")
    if not attr:
        attr = "TOOLS"
    module = importlib.import_module(module_name)
    obj = getattr(module, attr)
    if isinstance(obj, ToolRegistry):
        return obj.handlers(), obj
    if isinstance(obj, dict):
        if obj and all(isinstance(v, Tool) for v in obj.values()):
            registry = ToolRegistry()
            for tool in obj.values():
                registry.register(tool)
            return registry.handlers(), registry
        return obj, None
    raise ValueError(f"{spec!r} must be a ToolRegistry, a dict of handlers, or a dict of Tools.")
