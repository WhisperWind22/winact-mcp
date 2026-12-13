"""Opt-in read-only semantic UIA tools for one local stdio client."""

from __future__ import annotations

from typing import Any

from winact_mcp.backends.semantic_process import SemanticProcess
from winact_mcp.core.semantic_uia import MAX_VALUE, UiaUnavailable
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.uia_refs import StaleReference

from .context import ToolContext
from .contracts import ToolHandler


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    worker = context.backends.setdefault("semantic_uia", SemanticProcess())

    def request(operation: str, **arguments: Any) -> ToolResultEnvelope:
        tool = f"ui_{operation}"
        try:
            result = worker.request(operation, arguments)
        except StaleReference:
            return ToolResultEnvelope(status="error", tool=tool, text="stale_uia_ref", error="stale_uia_ref")
        except ValueError:
            return ToolResultEnvelope(status="error", tool=tool, text="invalid_uia_request", error="invalid_uia_request")
        except (UiaUnavailable, OSError):
            return ToolResultEnvelope(status="unavailable", tool=tool, text="uia_unavailable", error="uia_unavailable")
        return ToolResultEnvelope(status="ok", tool=tool, text="Semantic UIA observation", data=result)

    def ui_snapshot(
        hwnd: int, parent_ref: str | None = None, depth: int = 3,
        max_nodes: int = 200, include_values: bool = False,
    ) -> ToolResultEnvelope:
        """Inspect an exact window or a referenced subtree."""
        return request("snapshot", hwnd=hwnd, parent_ref=parent_ref, depth=depth,
                       max_nodes=max_nodes, include_values=include_values)

    def ui_find(
        hwnd: int, name: str | None = None, automation_id: str | None = None,
        control_type: str | None = None, parent_ref: str | None = None, limit: int = 20,
    ) -> ToolResultEnvelope:
        """Find exact matches within one window or referenced subtree."""
        return request("find", hwnd=hwnd, name=name, automation_id=automation_id,
                       control_type=control_type, parent_ref=parent_ref, limit=limit)

    def ui_read(ref: str, max_chars: int = MAX_VALUE) -> ToolResultEnvelope:
        """Read a current element reference without accessing password values."""
        return request("read", ref=ref, max_chars=max_chars)

    return {"ui_snapshot": ui_snapshot, "ui_find": ui_find, "ui_read": ui_read}
