"""Small discovery surface; execution still uses the original typed SDK arguments."""

from __future__ import annotations

from functools import wraps
import inspect
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import ValidationError

from .schemas import CompactResult, ToolResultEnvelope
from .state.control_state import ControlLeaseManager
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
    "require_tooltip_match", "image_format", "jpeg_quality", "ttl_seconds",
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
    # The compact projection omits prose and redundant schema annotations,
    # never validation rules. Full field descriptions remain in tool_help.
    return {key: _schema(item, brief=brief)
            for key, item in value.items()
            if not (isinstance(item, str) and (key == "title" or brief and key == "description"))
            and not (brief and key == "default" and item is None)
            and not (brief and key == "type" and item == "string" and "enum" in value
                     and all(isinstance(v, str) for v in value["enum"]))}


def _reply(result: ToolResultEnvelope | CallToolResult) -> CallToolResult:
    if isinstance(result, CallToolResult):
        payload = result.structuredContent or {}
        return result.model_copy(update={"structuredContent": {
            k: v for k, v in payload.items() if k not in {"text", "compatibility"} and v is not None
        }})
    payload = result.model_dump(mode="json", exclude={"text", "compatibility"}, exclude_none=True)
    return CallToolResult(content=[], structuredContent=payload)


class LeaseMCP(FastMCP):
    """Project the app's shared lease at reply time, before SDK serialization."""

    _compact = False

    def __init__(self, *, lease: ControlLeaseManager, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lease = lease

    def reply_handler(self, handler: ToolHandler) -> ToolHandler:
        signature = inspect.signature(handler, eval_str=True)
        annotation = signature.return_annotation
        if not self._compact and not (isinstance(annotation, type) and issubclass(annotation, ToolResultEnvelope)):
            # A custom handler may have an unrelated structured schema.
            return handler

        @wraps(handler)
        async def invoke(**kwargs: Any) -> Any:
            result = handler(**kwargs)
            if inspect.isawaitable(result):
                result = await result
            remaining = self._lease.remaining_ms()
            if self._compact:
                # Preserve image blocks without duplicating structured data as text.
                reply = _reply(result)
                if reply.structuredContent is not None:
                    reply.structuredContent["lease_remaining_ms"] = remaining
                return reply
            if isinstance(result, ToolResultEnvelope) and result.lease_remaining_ms != remaining:
                return result.model_copy(update={"lease_remaining_ms": remaining})
            if isinstance(result, CallToolResult):
                payload = result.structuredContent
                if payload is not None and payload.get("lease_remaining_ms") != remaining:
                    return result.model_copy(update={"structuredContent": {**payload, "lease_remaining_ms": remaining}})
            return result

        if self._compact:
            setattr(invoke, "__signature__", signature.replace(return_annotation=CompactResult))
        return invoke

    def _tool_error(self, name: str, reason: str) -> CallToolResult:
        # The SDK's raw validation message can include the entire argument map.
        payload = {"tool": name, "status": "error", "error": reason, "data": {},
                   "lease_remaining_ms": self._lease.remaining_ms()}
        if not self._compact:
            payload["text"] = reason
        return CallToolResult(isError=True, content=[TextContent(type="text", text=reason)],
                              structuredContent=payload)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            if isinstance(exc.__cause__, ValidationError):
                return self._tool_error(name, "validation_failed")
            if exc.__cause__ is None:
                return self._tool_error(name, "unknown_tool")
            # Keep direct Python exception semantics; never expose SDK exception
            # details or imply a failed handler is safe to replay over MCP.
            try:
                self.get_context().request_context
            except ValueError:
                raise exc from None
            return self._tool_error(name, "tool_execution_failed")


class CompactMCP(LeaseMCP):
    """One app-local projection. No global registry edits or second dispatcher."""

    _compact = True

    def __init__(self, *, config: dict[str, Any], profile: str = "", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._brief = profile == "poe2"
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

        self.add_tool(self.reply_handler(tool_help), name="tool_help",
                      description="Show full parameter help, defaults and advanced options for one listed tool. No execution.",
                      annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
                      structured_output=True)

    async def list_tools(self) -> list[Tool]:
        if not self._visible:
            for tool in await super().list_tools():
                if tool.name == "operation_results":
                    tool = tool.model_copy(update={"description": (
                        "Last inspection/scan: use original frame_id and same active lease within 60s. "
                        "Five rows per page, one text_ref/image_ref, or refs=[...] for 1–20 text refs. No replay."
                    )})
                schema = tool.inputSchema
                properties = schema["properties"]
                advanced = (properties.keys() & _ADVANCED) - set(schema.get("required", ()))
                if tool.name == "type_text_checked":
                    advanced.discard("method")
                if tool.name == "inspect_many" and "limit" in properties:
                    advanced.add("limit")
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
                projection = {**documented, "properties": visible}
                if tool.name == "action_sequence":
                    # Keep the full discriminated union in tool_help. Sending
                    # every nested action schema on each discovery is costly.
                    projection.pop("$defs", None)
                    visible["actions"] = {"type": "array", "minItems": 1, "maxItems": 12,
                                          "items": {"type": "object"}, "description": "See tool_help(name)."}
                    if "guard" in visible:
                        visible["guard"] = {"type": ["object", "null"]}
                projected = _schema(projection, brief=self._brief)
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
            try:
                arguments = self.arguments(name, arguments)
            except ValueError as exc:
                return self._tool_error(name, str(exc))
        return await super().call_tool(name, arguments)
