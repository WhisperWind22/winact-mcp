"""Small discovery surface; execution still uses the original typed SDK arguments."""

from __future__ import annotations

from collections.abc import Sequence
from functools import wraps
from hashlib import sha256
import json
from time import perf_counter_ns
import inspect
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.exceptions import UrlElicitationRequiredError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import ValidationError

from .core.timing import stage_times
from .schemas import CompactResult, ToolResultEnvelope, full_response
from .state.control_state import ControlLeaseManager
from .tool_documentation import COMPACT_TOOL_DESCRIPTIONS
from .tools.contracts import ToolHandler
from .tools.session import SessionMetrics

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
    "padding", "max_regions", "ignore_regions", "guard_regions", "baseline_frame_id",
    "original_ref", "export_json", "deduplicate",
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
    # Detailed object schemas remain available via tool_help. Keep scalar
    # constraints and the public field names on the discovery surface.
    if brief and "$ref" in value:
        return {"type": "object"}
    if brief and "anyOf" in value and len(value["anyOf"]) == 2 and value["anyOf"][1] == {"type": "null"}:
        base = _schema(value["anyOf"][0], brief=True)
        if "type" in base and "enum" not in base:
            return {**base, "type": [base["type"], "null"]}
    return {key: _schema(item, brief=brief)
            for key, item in value.items()
            if not (brief and key == "$defs")
            and not (isinstance(item, str) and (key == "title" or brief and key == "description"))
            and not (brief and key == "default" and (item is None or item is False))
            and not (brief and key == "type" and item == "string" and "enum" in value
                     and all(isinstance(v, str) for v in value["enum"]))}


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


_VALIDATION_REASONS = {
    "missing": "required",
    "extra_forbidden": "unexpected_field",
    "literal_error": "invalid_choice",
    "enum": "invalid_choice",
    "union_tag_not_found": "missing_discriminator",
    "union_tag_invalid": "invalid_discriminator",
    "int_type": "expected_integer",
    "int_parsing": "expected_integer",
    "bool_type": "expected_boolean",
    "bool_parsing": "expected_boolean",
    "string_type": "expected_string",
    "dict_type": "expected_object",
    "model_type": "expected_object",
    "model_attributes_type": "expected_object",
    "list_type": "expected_array",
    "tuple_type": "expected_array",
    "greater_than": "out_of_range",
    "greater_than_equal": "out_of_range",
    "less_than": "out_of_range",
    "less_than_equal": "out_of_range",
    "too_short": "too_short",
    "string_too_short": "too_short",
    "too_long": "too_long",
    "string_too_long": "too_long",
    "string_pattern_mismatch": "invalid_format",
}
_DEFS_PREFIX = "#/$defs/"


def _validation_details(schema: dict[str, Any], loc: tuple[str | int, ...],
                        code: str, options: Sequence[str]) -> dict[str, str]:
    """Walk the registered schema, not the request. Never render a union tag or map key."""
    defs = schema.get("$defs", {})
    end = len(loc) - (code == "extra_forbidden")
    pos = 0
    field = ""
    reason = "invalid_value"
    # Bound both path length and schema/loc traversal, including recursive refs.
    for _ in range(24):
        if "$ref" in schema:
            ref = schema["$ref"]
            if not ref.startswith(_DEFS_PREFIX) or (target := defs.get(ref.removeprefix(_DEFS_PREFIX))) is None:
                break
            schema = target
            continue
        if (branches := schema.get("anyOf")) and len(branches) == 2 and branches[1] == {"type": "null"}:
            schema = branches[0]
            continue
        if pos == end:
            if code in ("union_tag_not_found", "union_tag_invalid"):
                discriminator = schema.get("discriminator", {}).get("propertyName")
                if not discriminator or len(field) + len(discriminator) >= 128:
                    break
                field = f"{field}.{discriminator}" if field else discriminator
            reason = _VALIDATION_REASONS.get(code, reason)
            break
        # Untagged union errors describe one possible branch, not the
        # accepted type(s) of the field. Keep only the safe parent path.
        if branches or ("oneOf" in schema and "discriminator" not in schema):
            break

        part = loc[pos]
        pos += 1
        if isinstance(part, int):
            items = schema.get("prefixItems", ())
            child = items[part] if 0 <= part < len(items) else schema.get("items")
            if part < 0 or not isinstance(child, dict):
                break
            suffix = f"[{part}]" if part < 100_000 else "[*]"
        elif (discriminator := schema.get("discriminator")) is not None:
            ref = discriminator.get("mapping", {}).get(part, "")
            if not ref.startswith(_DEFS_PREFIX) or (target := defs.get(ref.removeprefix(_DEFS_PREFIX))) is None:
                break
            schema = target
            continue
        else:
            child = schema.get("properties", {}).get(part)
            if child is None:
                break
            suffix = f".{part}" if field else f"options.{part}" if part in options else part

        if len(field) + len(suffix) > 128:
            break
        field += suffix
        schema = child
    return {"field": field or "$", "reason": reason}


def _reply_data(name: str, data: dict[str, Any], minimal: bool, token: str | None,
                metrics: SessionMetrics) -> dict[str, Any]:
    if minimal and name in {"ui_snapshot", "ui_find"} and len(data.get("nodes", ())) > 1:
        # Every node has the same copied metadata, including unknown values.
        nodes = data["nodes"]
        columns = tuple(nodes[0])
        if all(row.keys() == nodes[0].keys() for row in nodes):
            short = {k: v for k, v in data.items() if k != "nodes"}
            short["node_columns"] = columns
            short["node_rows"] = [[row[key] for key in columns] for row in nodes]
            return short
    if minimal and name == "gw2_state":
        return {k: v for k, v in data.items() if k not in {"avatar_front", "camera_front", "tick_changed_at"}}
    if minimal and name == "gw2_route_guidance" and data.get("guidance_status") == "on_trail":
        # Keep arrival, hazards, signed deviation and the next cue. Static route
        # geometry and the underlying XYZ are available in compact/full replies.
        return {k: v for k, v in data.items() if k not in {
            "position", "next_point", "section_length_m", "progress_m", "recorded_mount_index",
        }}
    if minimal and name == "gw2_route_record" and "points" in data:
        columns = ("position", "elapsed_s", "tick", "mount_index", "marks")
        short = {k: v for k, v in data.items() if k != "points"}
        short["point_columns"] = columns
        short["point_rows"] = [[row[k] for k in columns] for row in data["points"]]
        return short
    if minimal and name == "gw2_hud" and "fields" in data:
        # A single frame timestamps every reading. Keep unknowns, reasons and partial evidence.
        fields = {
            key: {k: v for k, v in row.items() if k not in {"captured_at", "region"}}
            for key, row in data["fields"].items()
        }
        return {**data, "fields": fields}
    if name == "read_regions" and data.get("confirmed"):
        return {"confirmed": True, "regions": [
            {k: v for k, v in row.items() if k in {"id", "value", "confidence", "fields"}
             or not minimal and (k in {"status", "region"} or k == "text" and v != row["value"])}
            for row in data["regions"]
        ]}
    if name == "grid_scan" and data.get("snapshot_id") and "occupancy" in data:
        # The occupancy matrix already names every empty cell. Never infer
        # usable space from estimates; keep explicit evidence in that case.
        omitted = set() if data.get("occupancy_estimated") else {"empty_cells"}
        if minimal:
            omitted.update(("occupancy", "footprints", "points"))
        grid = data["grid"]
        total = grid["size"] ** 2 if "size" in grid else grid["columns"] * grid["rows"]
        every_cell = len(data["changed_cells"]) == total
        if every_cell:
            omitted.add("changed_cells")
        projected = {k: v for k, v in data.items() if k not in omitted}
        if every_cell:
            projected["all_cells_changed"] = True
        return projected
    if name == "observe" and minimal:
        return {k: v for k, v in data.items() if k not in {"process", "title", "window_rect", "topology_generation"}}
    if name == "session_metrics" and minimal and "totals" in data:
        return {k: v for k, v in data.items() if k != "tools"}
    if name in {"operation_results", "session_metrics"}:
        return data
    if name == "inspect_many" and token and data.get("results"):
        rows = data["results"]
        # A failed point need not expand every successful description. Keep
        # failed rows and image evidence intact, and live details retrievable.
        if minimal or (len(rows) > 1 and data.get("effect_verified") and not data.get("retry_indices")):
            keys = ("id", "index", "usable", "owner_verified", "confirmation", "text_ref", "history_ref")
            data = {**data, "results": [
                {key: row[key] for key in keys if key in row}
                if row.get("usable") and row.get("text_ref") and "text" in row and "image_status" not in row
                else {key: value for key, value in row.items() if key not in {"item", "x", "y"}}
                if minimal and row.get("status") == "ok" and row.get("text_ref") and "image_status" not in row
                else row for row in rows
            ]}
            # Minimal clients save each page. The cumulative index remains
            # on the live operation, not repeated on every subsequent page.
            if minimal or (data.get("requested") == len(rows) and data.get("confirmed") == len(rows)
                           and all("text" in row and "image_status" not in row for row in rows)):
                for key in ("confirmed_indices", "confirmed_refs", "tool"):
                    data.pop(key, None)
    if data.get("effect_verified") is not True or not token or not data.get("operation_id"):
        return data
    receipt = data.get("action_receipt") or {}
    cleanup = receipt.get("cleanup") or {}
    if (receipt.get("status") != "COMPLETED" or cleanup.get("status") != "ok"
            or cleanup.get("remaining_count") != 0 or cleanup.get("release_errors")):
        return data
    details = {"action_receipt": receipt}
    short = dict(data)
    del short["action_receipt"]
    if name == "act_checked" and data.get("guard_mode") == "strict" and not data.get("warnings"):
        for key in ("effect", "guard_mode", "ctrl", "shift", "alt", "button", "pointer_moved",
                    "observation", "last_confirmed_step"):
            if key in short:
                details[key] = short.pop(key)
    if minimal and name != "move_verified":
        short.pop("last_confirmed_step", None)
    metrics.remember(data["operation_id"], token, details)
    return short


def _reply(result: ToolResultEnvelope | CallToolResult) -> CallToolResult:
    if full_response.get():
        if isinstance(result, CallToolResult):
            return result
        return CallToolResult(content=[], structuredContent=result.model_dump(mode="json"))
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

    def __init__(self, *, lease: ControlLeaseManager, metrics: SessionMetrics,
                 profile: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._lease = lease
        self._metrics = metrics
        self._profile = profile
        self._catalog: dict[str, dict[str, Any]] = {}
        self._hashes: dict[str, str] = {}
        self._schema_hash = ""

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            schema = tool.inputSchema
            mode = {"enum": ["minimal", "compact", "full"], "default": "compact", "type": "string",
                    "description": "Reply detail. Never suppresses errors or uncertain delivery."}
            tool.inputSchema = {**schema, "properties": {**schema.get("properties", {}), "response_mode": mode}}
        if not self._compact and not self._catalog:
            self._index(tools, {})
        return tools

    def _index(self, tools: list[Tool], help_records: dict[str, dict[str, Any]]) -> None:
        for tool in tools:
            entry = help_records.get(tool.name) or {
                "name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema,
            }
            self._catalog[tool.name] = entry
            self._hashes[tool.name] = _digest([entry, tool.outputSchema])
        self._schema_hash = _digest(self._hashes)

    def capabilities(self, known: dict[str, str] | None) -> dict[str, Any]:
        result: dict[str, Any] = {"profile": self._profile, "schema_version": 1, "schema_hash": self._schema_hash}
        if known is not None:
            changed = {name: value for name, value in self._hashes.items() if known.get(name) != value}
            result.update(hashes=changed, removed=sorted(known.keys() - self._hashes.keys()),
                          changed=[self._catalog[name] for name in changed])
        if "type_text_checked" in self._catalog:
            result["text_methods"] = ["unicode", "clipboard"]
        if "observe" in self._catalog:
            result["examples"] = {"observe": {"hwnd": 100, "capture_mode": "id_only"},
                                  "session_metrics": {}, "server_info": {"known_schemas": {}}}
        if "keypress_checked" in self._catalog:
            from .core.gestures import _KEYS, _MODIFIERS
            result.update(keys=sorted(_KEYS), modifiers=sorted(_MODIFIERS))
        return result

    def reply_handler(self, handler: ToolHandler) -> ToolHandler:
        signature = inspect.signature(handler, eval_str=True)
        annotation = signature.return_annotation
        if not self._compact and not (isinstance(annotation, type) and issubclass(annotation, ToolResultEnvelope)):
            # A custom handler may have an unrelated structured schema.
            return handler

        @wraps(handler)
        async def invoke(**kwargs: Any) -> Any:
            try:
                result = handler(**kwargs)
                if inspect.isawaitable(result):
                    result = await result
            except ValidationError:
                # Handler validation can fail after input. Never classify that
                # as a pre-dispatch refusal or expose the invalid payload.
                raise ToolError("tool_execution_failed") from None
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

    def _tool_error(self, name: str, reason: str, *, data: dict[str, Any] | None = None,
                    message: str | None = None) -> CallToolResult:
        # The SDK's raw validation message can include the entire argument map.
        payload = {"tool": name, "status": "error", "error": reason, "data": data or {},
                   "lease_remaining_ms": self._lease.remaining_ms()}
        message = message or reason
        if not self._compact:
            payload["text"] = message
        return CallToolResult(isError=True, content=[TextContent(type="text", text=message)],
                              structuredContent=payload)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self._catalog:
            await self.list_tools()
        start = perf_counter_ns()
        stages: dict[str, int] = {}
        mode = arguments.get("response_mode", "compact")
        if mode not in ("compact", "minimal", "full"):
            result = self._tool_error(name, "invalid_response_mode")
        elif name == "action_sequence" and (
            "effect_space" in arguments
            or isinstance(options := arguments.get("options"), dict) and "effect_space" in options
        ):
            result = self._effect_space_error("unknown_argument_or_misplaced_option")
        else:
            args = {k: v for k, v in arguments.items() if k != "response_mode"} if "response_mode" in arguments else arguments
            reset = full_response.set(mode == "full")
            timing_reset = stage_times.set(stages)
            try:
                result = await self._dispatch(name, args)
            finally:
                stage_times.reset(timing_reset)
                full_response.reset(reset)
            if mode != "full" and not args.get("auto_lease"):
                result = self._project(result, mode, args.get("control_lease_token"))
        self._metrics.record(name if name in self._catalog else "unknown", arguments, result,
                             (perf_counter_ns() - start) // 1000, stages)
        return result

    def _project(self, result: Any, mode: str, token: str | None) -> Any:
        if isinstance(result, tuple):
            _, payload = result
            if payload.get("status") != "ok" or "tool" not in payload:
                return result
            result = CallToolResult(content=[], structuredContent=payload)
        if not isinstance(result, CallToolResult):
            return result
        body = result.structuredContent
        if not body or body.get("status") != "ok" or body.get("error") or result.isError:
            return result
        data = body.get("data", {})
        body["data"] = _reply_data(body.get("tool", ""), data, mode == "minimal", token, self._metrics)
        if not self._compact:
            # Full-profile clients still validate the legacy required text key.
            if data and "text" in body and body["text"].startswith(("{", "[")):
                body["text"] = ""
            for key in ("compatibility", "error", "image", "payload"):
                if not body.get(key):
                    body.pop(key, None)
        return result

    def _effect_space_error(self, reason: str, index: int | None = None) -> CallToolResult:
        step = "i" if index is None else str(index)
        return self._tool_error("action_sequence", reason, data={
            "field": f"actions[{step}].effect_space",
            "example": '{"effect_space":"window"} inside a step with effect',
        })

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> Any:
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return self._tool_error(name, "unknown_tool")
        metadata = tool.fn_metadata
        # Use the SDK's generated argument model and normalization, but catch
        # validation here, before Tool.run interpolates raw inputs into ToolError.
        try:
            validated = metadata.arg_model.model_validate(metadata.pre_parse_json(arguments))
        except ValidationError as exc:
            errors = exc.errors(include_input=False, include_context=False, include_url=False)
            if name == "action_sequence":
                for error in errors:
                    loc = error["loc"]
                    if (len(loc) in (3, 4) and loc[0] == "actions" and isinstance(loc[1], int)
                            and loc[-1] == "effect_space"):
                        return self._effect_space_error("validation_failed", loc[1])
            if not errors:
                return self._tool_error(name, "validation_failed")
            first = errors[0]
            options = self._catalog.get(name, {}).get("options", ())
            data: dict[str, Any] = _validation_details(tool.parameters, first["loc"], first["type"], options)
            if (name == "keypress_checked" and data["field"] == "duration_ms"
                    and data["reason"] == "out_of_range"):
                duration = tool.parameters["properties"]["duration_ms"]
                data.update(minimum=duration["minimum"], maximum=duration["maximum"], input_sent=False)
                return self._tool_error(name, "validation_failed", data=data, message=(
                    f"validation_failed: {name}.duration_ms "
                    f"({duration['minimum']}..{duration['maximum']} ms, input_sent=false)"
                ))
            return self._tool_error(name, "validation_failed", data=data)
        context = self.get_context()
        try:
            kwargs = validated.model_dump_one_level()
            if tool.context_kwarg is not None:
                kwargs[tool.context_kwarg] = context
            result = await tool.fn(**kwargs) if tool.is_async else tool.fn(**kwargs)
            return metadata.convert_result(result)
        except UrlElicitationRequiredError:
            raise
        except Exception:
            # A handler or response validation failure can happen after input.
            # Preserve direct-call exception semantics without formatting either
            # the original exception or any of its potentially private inputs.
            try:
                context.request_context
            except ValueError:
                raise ToolError("tool_execution_failed") from None
            return self._tool_error(name, "tool_execution_failed")


class CompactMCP(LeaseMCP):
    """One app-local projection. No global registry edits or second dispatcher."""

    _compact = True

    def __init__(self, *, config: dict[str, Any], profile: str = "", **kwargs: Any) -> None:
        super().__init__(profile=profile, **kwargs)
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
                description = COMPACT_TOOL_DESCRIPTIONS.get(tool.name, tool.description)
                details: dict[str, Any] = {"name": tool.name, "description": description,
                                           "inputSchema": documented, "options": sorted(advanced)}
                if description != tool.description:
                    details["full_description"] = tool.description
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
                elif tool.name == "gw2_route_record":
                    # One generic object per union arm would make every request match
                    # multiple oneOf branches after removing definitions in brief mode.
                    tags = visible["request"]["discriminator"]["mapping"]
                    visible["request"] = {"type": "object", "required": ["action"],
                                          "properties": {"action": {"enum": list(tags)}}}
                elif tool.name == "gw2_route_guidance":
                    visible["screen_evidence"] = {"type": ["object", "null"]}
                elif tool.name == "act_checked":
                    # Keep required rectangles usable in discovery without expanding
                    # the definitions of unrelated models.
                    rectangle = schema.get("$defs", {}).get("Rectangle")
                    if rectangle is not None:
                        for name in ("guard", "effect"):
                            field = visible.get(name, {})
                            if field.get("$ref") == "#/$defs/Rectangle":
                                visible[name] = rectangle
                projected = _schema(projection, brief=True)
                self._visible[tool.name] = tool.model_copy(update={
                    "description": description,
                    "inputSchema": projected, "outputSchema": _schema(tool.outputSchema),
                })
            self._index(list(self._visible.values()), self._help)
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

    async def _dispatch(self, name: str, arguments: dict[str, Any]) -> Any:
        if name in self._visible:
            try:
                arguments = self.arguments(name, arguments)
            except ValueError as exc:
                return self._tool_error(name, str(exc))
        return await super()._dispatch(name, arguments)
