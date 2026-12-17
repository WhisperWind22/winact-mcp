"""Built-in extension catalog. Descriptors must not import optional runtimes."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

TOOL_PROFILES = ("full", "desktop", "observe", "poe2", "wow", "diagnostics")
COMPACT_PROFILES = frozenset(TOOL_PROFILES) - {"full", "observe"}
ExtensionGate = Literal["wow", "ufo", "native", "semantic", "checked", "inventory", "poe2"]


@dataclass(frozen=True, slots=True)
class ExtensionTool:
    name: str
    description: str
    # Migrated tools get their order and policy from the frozen matrix instead.
    order: int | None = None
    category: str = "input"
    read_only: bool = False
    image: bool = False
    policy: AddedToolPolicy | None = None


@dataclass(frozen=True, slots=True)
class AddedToolPolicy:
    handler_module: str
    default_exposure: str
    security_gate: str
    compatibility_status: str
    requires: str


@dataclass(frozen=True, slots=True)
class BuiltinExtension:
    name: ExtensionGate
    tools: tuple[ExtensionTool, ...] = ()
    policy: AddedToolPolicy | None = None
    aliases: tuple[str, ...] = ()
    includes: tuple[ExtensionGate, ...] = ()
    profile: str = "full"
    required_transport: str | None = None
    desktop_install: bool = False
    behavior_for: tuple[str, ...] = ()
    compatibility_note: str = ""

    @property
    def supports_dual(self) -> bool:
        return self.profile == "full" and self.required_transport is None

    def compatibility_metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "canonical_name": self.name,
            "aliases": list(self.aliases),
            "mcp_tool_names": [tool.name for tool in self.tools],
        }
        if self.aliases:
            metadata["canonical_examples_only"] = True
        if self.includes:
            metadata["includes"] = list(self.includes)
        if self.behavior_for:
            metadata.update(
                adds_mcp_tool_names=bool(self.tools),
                behavior_backend_gate_for=list(self.behavior_for),
                alternate_behavior_for=list(self.behavior_for),
                compatibility_note=self.compatibility_note,
            )
        return metadata


_FRAME_POLICY = AddedToolPolicy(
    handler_module="winact_mcp.tools.checked",
    default_exposure="opt-in full or poe2 profile",
    security_gate="explicit opt-in; foreground window; input requires lease and single-use frame",
    compatibility_status="additive frame-bound operations",
    requires="Windows region capture",
)


def _offline(module: str) -> AddedToolPolicy:
    return AddedToolPolicy(
        handler_module=module, default_exposure="opt-in full or poe2 profile",
        security_gate="caller-supplied evidence only; no desktop access or input",
        compatibility_status="additive offline analysis", requires="no optional backend",
    )


_COMPARE_POLICY = _offline("winact_mcp.extensions.poe2_compare")

_BUILTINS = (
    BuiltinExtension(
        "wow", aliases=("game",), desktop_install=True,
        tools=(
            ExtensionTool("wow_drag_drop", "Run the optional game-oriented left-button drag helper with target checks and optional before/after capture evidence. Requires the wow extension and configured input/output permissions."),
            ExtensionTool("play_script", "Execute a bounded optional wow input macro with explicit operations, target/lease checks and failure cleanup. Requires the wow extension; inspect partial execution and cleanup evidence before deciding whether to retry."),
        ),
    ),
    BuiltinExtension(
        "ufo",
        tools=(ExtensionTool("ufo_run", "Run a task through an explicitly injected optional UFO adapter. Requires the ufo extension and runtime adapter; the server does not discover or install an autonomous agent automatically."),),
    ),
    BuiltinExtension(
        "native", behavior_for=("screenshot", "capture_diagnostics", "record_region"),
        compatibility_note=(
            "Native is an optional backend/behavior gate for existing capture tools; "
            "it does not add standalone legacy MCP tool names."
        ),
    ),
    BuiltinExtension(
        "semantic", profile="observe", required_transport="stdio",
        policy=AddedToolPolicy(
            handler_module="winact_mcp.tools.semantic",
            default_exposure="opt-in observe stdio only",
            security_gate="explicit semantic opt-in; local stdio observe profile; password values refused",
            compatibility_status="additive semantic observation API",
            requires="Windows UI Automation",
        ),
        tools=(
            ExtensionTool("ui_snapshot", "Read a bounded semantic accessibility tree for one exact hwnd or a referenced subtree. Only available with the semantic extension on local stdio observe. Values are opt-in; password/unknown-protection values are not read. Check complete and reasons before treating the result as exhaustive.", 100002, "window", read_only=True),
            ExtensionTool("ui_find", "Find exact, case-sensitive matches within one hwnd or a referenced subtree; supplied name, automation_id and control_type filters are combined. Returns temporary refs for ui_read. Check complete and reasons: an incomplete empty result does not prove absence. Local stdio observe with semantic opt-in only.", 100003, "window", read_only=True),
            ExtensionTool("ui_read", "Read the current value/text of a temporary semantic UIA ref without fetching password or unknown-protection values. Inspect value_status and complete. Re-observe after stale_uia_ref or a worker restart; local stdio observe with semantic opt-in only.", 100004, "window", read_only=True),
        ),
    ),
    BuiltinExtension(
        "checked", policy=_FRAME_POLICY, desktop_install=True,
        tools=(
            ExtensionTool("observe", "Capture foreground window or crop. Single-use frame_id, 30s by default (max 120s); next observe replaces it. Use original pixels.", 100005, "capture", read_only=True, image=True),
            ExtensionTool("act_checked", "Click once with optional modifiers. Check input_sent separately from effect_verified. Never replay on timeout.", 100006, image=True),
            ExtensionTool("scroll_checked", "Move to x,y and send wheel notches. No replay.", 100024, image=True),
            ExtensionTool("keypress_checked", "Press a physical scan-code key with optional modifiers in the foreground window.", 100025, image=True),
            ExtensionTool("type_text_checked", "Type one line in the focused field. Clipboard mode overwrites the clipboard. Never sends Enter.", 100026, image=True),
            ExtensionTool("drag_checked", "Drag once between frame points. Use move_verified for items.", 100027, image=True),
            ExtensionTool("action_sequence", "1–12 UI steps in original frame coordinates. No combat, loops or replay. Check steps before continuing.", 100028, image=True),
            ExtensionTool("observe_regions", "Capture up to 16 named foreground window crops at once. Returns a vertical image strip and original screen origins. The capture ID cannot authorize input.", 100009, "capture", read_only=True, image=True),
            ExtensionTool("operation_status", "Look up a finished checked action by its original frame ID under the same active lease. Unknown is never permission to replay.", 100010, "control", read_only=True),
            ExtensionTool("operation_history", "Read recent checked-action receipts for the current lease in this server instance, newest first. No images or item text.", 100011, "control", read_only=True),
            ExtensionTool("hover_scan", "Hover 1–20 points without clicks, keys or clipboard access. guard_mode: strict checks pixels, relaxed warns on target drift, off skips pixel guards. Check image_status. Direct calls only.", 100015, image=True),
            ExtensionTool("operation_cancel", "Stop an active scan before the next point using its original frame ID. Does not undo input. Direct calls only.", 100016, "control"),
            ExtensionTool("operation_results", "Retrieve up to five rows or one validated text or image reference from the last scan under the same lease, for 60 seconds. Direct calls only.", 100017, "control", read_only=True, image=True),
            ExtensionTool("pan_checked", "Drag once and require two unique observed landmarks to agree on a nonzero displacement. Use the returned fresh frame only on success.", 100018, image=True),
        ),
    ),
    BuiltinExtension(
        "inventory", includes=("checked",), policy=_FRAME_POLICY, desktop_install=True,
        tools=(
            ExtensionTool("move_verified", "One drag or pick/place. Direct poe2 verifies both copies and the held sprite. For an interrupted pickup use cursor_state then recover with continuation_id; never replay pickup.", 100008, image=True),
            ExtensionTool("plan_inventory", "Dry run on one grid. Sort known footprints by class and required level (missing first). Check temporary moves and conservation. No input.", 100012, "analysis", read_only=True, policy=_offline("winact_mcp.extensions.grid")),
            ExtensionTool("grid_scan", "Auto-calibrate a visible 12x12 or 24x24 grid from frame_id. Cell centers are geometry, not item evidence. Supply both reference and outline for footprint detection. No input.", 100020, "analysis", read_only=True),
        ),
    ),
    BuiltinExtension(
        "poe2", includes=("inventory",), policy=_FRAME_POLICY, desktop_install=True,
        tools=(
            ExtensionTool("inspect_item", "Hover and overwrite clipboard up to twice. Use text and text_ref only when usable. A null owner can be corroborated by repeat copy or tooltip; strict mode requires PID.", 100007, image=True),
            ExtensionTool("compare_items", "Compare supplied PoE 2 item copies offline. Separate supported charge changes from stable differences. Equal properties alone cannot identify an instance.", 100013, "analysis", read_only=True, policy=_COMPARE_POLICY),
            ExtensionTool("compare_loadouts", "Compare supplied equipment, backpack, cursor and character observations offline. Inspect missing evidence and trade-offs; this never moves items.", 100014, "analysis", read_only=True, policy=_COMPARE_POLICY),
            ExtensionTool("inspect_many", "Ctrl+C at 1–576 points, 20 per page (max 50). Check usable and retry_indices. Resume with fresh frame and resume_id.", 100019, image=True),
            ExtensionTool("cursor_state", "Observe a carried item against a continuation or observed source without input. Null means unknown. Never infer safe placement from occupancy or tint alone.", 100021, "analysis", read_only=True),
            ExtensionTool("execute_inventory_plan", "Direct only. Dry run by default. Live execution reads items with Ctrl+C, verifies one-tab transfers and stops on drift. Cancel at a checkpoint; never replay an uncertain step.", 100022),
            ExtensionTool("inventory_move_journal", "Page through verified direct and planned moves for this lease. Missing entries never authorize replay.", 100023, "control", read_only=True),
        ),
    ),
)

BUILTIN_EXTENSIONS: MappingProxyType[str, BuiltinExtension] = MappingProxyType(
    {ext.name: ext for ext in _BUILTINS}
)
CANONICAL_EXTENSION_NAMES = tuple(BUILTIN_EXTENSIONS)
EXTENSION_ALIASES = {alias: ext.name for ext in _BUILTINS for alias in ext.aliases}
EXTENSION_COMPATIBILITY_METADATA = {ext.name: ext.compatibility_metadata() for ext in _BUILTINS}
NATIVE_BEHAVIOR_NAMES = BUILTIN_EXTENSIONS["native"].behavior_for
FRAME_TOOL_NAMES = frozenset(
    tool.name for ext in _BUILTINS for tool in ext.tools if (tool.policy or ext.policy) is _FRAME_POLICY
)
DESKTOP_INSTALL_EXTENSIONS = tuple(
    ext.name for ext in _BUILTINS if ext.desktop_install and ext.supports_dual
)


def validate_extension_mode(enabled: frozenset[str], *, transport: str, tool_profile: str) -> None:
    """Compact profiles hide full-only tools. Transport-restricted gates fail closed."""
    for name in enabled:
        ext = BUILTIN_EXTENSIONS[name]
        if ext.required_transport and (transport != ext.required_transport or tool_profile != ext.profile):
            raise ValueError(f"{name}_requires_{ext.required_transport}_{ext.profile}")


__all__ = [
    "BUILTIN_EXTENSIONS",
    "CANONICAL_EXTENSION_NAMES",
    "COMPACT_PROFILES",
    "DESKTOP_INSTALL_EXTENSIONS",
    "EXTENSION_ALIASES",
    "EXTENSION_COMPATIBILITY_METADATA",
    "ExtensionGate",
    "FRAME_TOOL_NAMES",
    "NATIVE_BEHAVIOR_NAMES",
    "TOOL_PROFILES",
    "validate_extension_mode",
]
