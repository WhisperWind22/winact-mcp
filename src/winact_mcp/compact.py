"""Small discovery surface; execution still uses the original typed SDK arguments."""

from __future__ import annotations

from functools import wraps
import inspect
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, Tool, ToolAnnotations

from .schemas import CompactResult, ToolResultEnvelope
from .tools.contracts import ToolHandler

# Only move optional fields. Keep authorization, targets, expected effects and
# cleanup controls visible. The help record uses the original typed schemas.
_ADVANCED = frozenset({
    "allow_ownerless", "capture_tooltips", "columns", "delay_ms", "timeout_ms",
    "profile", "input_backend", "control_lease_owner", "retry_interval_ms", "retries",
    "focus_settle_ms", "post_settle_ms", "diff_threshold", "scene_threshold",
    "hold_before", "hold_after", "move_steps", "interval", "tick_ms", "tag",
    "element_name", "control_type", "activate", "foreground", "method", "backend",
    "verify_region", "expect_region", "verify_condition", "compact",
})
_EXAMPLES: dict[str, dict[str, Any]] = {
    "inspect_many": {"capture_tooltips": True, "delay_ms": 350},
    "inspect_item": {"allow_ownerless": False},
    "hover_scan": {"columns": 2, "delay_ms": 350},
    "click": {"post_settle_ms": 200},
    "drag": {"move_steps": 12},
}


def _schema(value: Any, *, brief: bool = False) -> Any:
    """Keep constraints, names and $refs; verbose planner docs live in tool_help."""
    if isinstance(value, list):
        return [_schema(item, brief=brief) for item in value]
    if not isinstance(value, dict):
        return value
    return {key: _schema(item, brief=brief) for key, item in value.items()
            if not (isinstance(item, str) and (key == "title" or brief and key == "description"))}


def _reply(result: ToolResultEnvelope | CallToolResult) -> CallToolResult:
    if isinstance(result, CallToolResult):
        payload = result.structuredContent or {}
        return result.model_copy(update={"structuredContent": {
            k: v for k, v in payload.items() if k not in {"text", "compatibility"} and v is not None
        }})
    payload = result.model_dump(mode="json", exclude={"text", "compatibility"}, exclude_none=True)
    return CallToolResult(content=[], structuredContent=payload)


def compact_handler(handler: ToolHandler) -> ToolHandler:
    # Returning an explicit CallToolResult prevents FastMCP from encoding the
    # whole envelope again as a TextContent block. Preserve real image blocks.
    @wraps(handler)
    async def invoke(**kwargs: Any) -> CallToolResult:
        result = handler(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _reply(result)

    signature = inspect.signature(handler, eval_str=True).replace(return_annotation=CompactResult)
    setattr(invoke, "__signature__", signature)
    return invoke


class CompactMCP(FastMCP):
    """One app-local projection. No global registry edits or second dispatcher."""

    def __init__(self, *, config: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._defaults: dict[str, dict[str, Any]] = config.get("compact", {})
        self._strict_owner = config.get("poe2_require_clipboard_owner", False)
        self._help: dict[str, dict[str, Any]] = {}
        self._visible: dict[str, Tool] = {}

    def register_help(self) -> None:
        def tool_help(name: str) -> ToolResultEnvelope:
            details = self._help.get(name)
            if details is None:
                return ToolResultEnvelope(tool="tool_help", status="error", error="unknown_tool", text="")
            return ToolResultEnvelope(tool="tool_help", status="ok", text="", data=details)

        self.add_tool(compact_handler(tool_help), name="tool_help",
                      description="Show full parameter help, defaults and advanced options for one listed tool. No execution.",
                      annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                      structured_output=True)

    async def list_tools(self) -> list[Tool]:
        if not self._visible:
            for tool in await super().list_tools():
                if tool.name == "operation_results":
                    tool = tool.model_copy(update={"description": (
                        "Get full parsed items and receipt for the last inspection or scan. Use original frame_id "
                        "and same active lease within 60s. Five rows per page, or one text_ref/image_ref. No replay."
                    )})
                schema = tool.inputSchema
                properties = schema["properties"]
                advanced = (properties.keys() & _ADVANCED) - set(schema.get("required", ()))
                defaults = self._defaults.get(tool.name, {})
                visible = {k: v for k, v in properties.items() if k not in advanced}
                documented = {**schema, "properties": dict(visible), "additionalProperties": False}
                details: dict[str, Any] = {"name": tool.name, "description": tool.description,
                                           "inputSchema": documented, "options": sorted(advanced)}
                if advanced:
                    fields = {k: {**properties[k], "default": defaults.get(k, properties[k].get("default"))}
                              for k in sorted(advanced)}
                    if self._strict_owner and "allow_ownerless" in fields:
                        fields["allow_ownerless"]["default"] = False
                        details["require_clipboard_owner"] = True
                    documented["properties"]["options"] = {
                        "type": "object", "properties": fields, "additionalProperties": False,
                    }
                    example = _EXAMPLES.get(tool.name)
                    if example and example.keys() <= advanced:
                        details["example"] = {"options": example}
                    visible["options"] = {"type": "object", "description": "See tool_help(name)."}
                self._help[tool.name] = details
                projected = _schema({**documented, "properties": visible}, brief=tool.name == "plan_inventory")
                self._visible[tool.name] = tool.model_copy(update={
                    "inputSchema": projected, "outputSchema": _schema(tool.outputSchema),
                })
        return list(self._visible.values())

    def arguments(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        visible = self._visible[name].inputSchema["properties"]
        if not arguments.keys() <= visible.keys():
            raise ValueError("unknown_argument_or_misplaced_option: see tool_help")
        defaults = self._defaults.get(name)
        if "options" not in arguments:
            return {**defaults, **arguments} if defaults else arguments
        options = arguments["options"]
        if not isinstance(options, dict) or any(k not in self._help[name]["options"] for k in options):
            raise ValueError("invalid_options: see tool_help")
        merged = {**(defaults or {}), **arguments, **options}
        merged.pop("options", None)
        return merged

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self._visible:
            await self.list_tools()
        if name in self._visible:
            arguments = self.arguments(name, arguments)
        return await super().call_tool(name, arguments)
