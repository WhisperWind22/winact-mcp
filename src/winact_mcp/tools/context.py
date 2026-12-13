"""Shared import-safe tool context contracts for future tool modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_DENY_TOOLS = frozenset({"set_clipboard", "launch_app", "window_close", "uac_respond"})


class PolicyHook(Protocol):
    """Policy decision hook; annotations are never authorization."""

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool: ...


@dataclass(slots=True)
class ToolContext:
    """Injected runtime dependencies for tool handlers.

    Construction is intentionally inert: no GUI backend, process, filesystem root,
    sidecar, or optional dependency is initialized here.
    """

    backends: dict[str, Any] = field(default_factory=dict)
    policy: PolicyHook | None = None
    config: dict[str, Any] = field(default_factory=dict)
    _default_held_inputs: Any = field(default_factory=lambda: None, init=False, repr=False, compare=False)
    _default_control_lease: Any = field(default_factory=lambda: None, init=False, repr=False, compare=False)

    def check_policy(self, name: str, arguments: dict[str, Any]) -> bool:
        """Return explicit policy-hook approval when configured.

        Destructive guarded actions fail closed when no policy hook is installed;
        annotations are advisory only and never grant authorization.
        """
        if self.policy is None:
            return name not in DEFAULT_DENY_TOOLS
        return bool(self.policy.allow_tool(name, arguments))


__all__ = ["DEFAULT_DENY_TOOLS", "PolicyHook", "ToolContext"]
