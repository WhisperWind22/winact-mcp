"""Built-in extension catalog. Descriptors must not import optional runtimes."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from .game_profiles import GAME_PROFILES

TOOL_PROFILES = ("full", "desktop", "observe", *(game.name for game in GAME_PROFILES), "diagnostics")
COMPACT_PROFILES = frozenset(TOOL_PROFILES) - {"full", "observe"}
ExtensionGate = Literal["wow", "ufo", "native", "semantic", "semantic_actions", "checked", "inventory", "poe2", "gw2"]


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
_VISION_POLICY = AddedToolPolicy(
    handler_module="winact_mcp.tools.vision", default_exposure="checked opt-in",
    security_gate="foreground window and active lease; no input",
    compatibility_status="additive regional vision", requires="Windows region capture",
)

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
            default_exposure="local stdio observe or included by semantic_actions",
            security_gate="explicit local stdio opt-in; password values refused",
            compatibility_status="additive semantic observation API",
            requires="Windows UI Automation",
        ),
        tools=(
            ExtensionTool("ui_snapshot", "Read one HWND or referenced subtree. Values are opt-in; password and unknown protection excluded. Check complete and reasons.", 100002, "window", read_only=True),
            ExtensionTool("ui_find", "Find exact, case-sensitive matches within one HWND or subtree. Filters are combined. Check complete and reasons; incomplete results cannot prove absence.", 100003, "window", read_only=True),
            ExtensionTool("ui_read", "Read a current UIA ref without fetching password or unknown-protection values. Inspect value_status and complete. Re-observe after stale_uia_ref.", 100004, "window", read_only=True),
        ),
    ),
    BuiltinExtension(
        "semantic_actions", includes=("semantic",), profile="desktop", required_transport="stdio",
        policy=AddedToolPolicy(
            handler_module="winact_mcp.tools.semantic_actions",
            default_exposure="opt-in desktop stdio only",
            security_gate="foreground HWND/PID and retained ref; input policy and lease for mutations",
            compatibility_status="additive semantic actions; native acceptance pending",
            requires="Windows UI Automation",
        ),
        tools=(
            ExtensionTool("ui_invoke", "Invoke once. Supply an independent postcondition for verification. Never replay an uncertain outcome.", 100053),
            ExtensionTool("ui_fill", "Set a writable ValuePattern once and verify exact equality. No keyboard fallback.", 100054),
            ExtensionTool("ui_select", "Select one retained SelectionItem and verify its current selection state.", 100055),
            ExtensionTool("ui_toggle", "Set a checkbox to the desired boolean state. Never toggle blindly.", 100056),
            ExtensionTool("ui_wait", "Wait for a retained control to reach the desired state without sending input.", 100057, "window", read_only=True),
        ),
    ),
    BuiltinExtension(
        "checked", policy=_FRAME_POLICY, desktop_install=True,
        tools=(
            ExtensionTool("observe", (
                "Capture the foreground window or a crop in original pixels. Up to four single-use IDs per window; "
                "30s by default, max 120s. same_as refers to an earlier image; no new image is attached. "
                "If the requested window loses focus, target_mismatch refuses capture; this tool never activates it."
            ), 100005, "capture", read_only=True, image=True),
            ExtensionTool("act_checked", (
                "Click once with optional modifiers. Use zero-based physical pixels of the original observe image "
                "for x, y and guard. guard and effect require {left, top, width, height}; effect uses the same "
                "origin by default (effect_space=window uses the window origin). "
                "Check input_sent separately from effect_verified. Never replay on timeout."
            ), 100006, image=True),
            ExtensionTool("scroll_checked", "Move to x,y and send wheel notches. No replay.", 100024, image=True),
            ExtensionTool("keypress_checked", "Press a physical scan-code key with optional modifiers in the foreground window.", 100025, image=True),
            ExtensionTool("type_text_checked", "Type one line in the focused field. Clipboard mode overwrites the clipboard. Never sends Enter.", 100026, image=True),
            ExtensionTool("drag_checked", "Drag once. Relative SendInput requires a strict guard covering start; sent counts are not proof of rotation. Use move_verified for items.", 100027, image=True),
            ExtensionTool("action_sequence", "1–12 steps. Use when, verify_state and skip_if_satisfied. Separate purchases and irreversible confirmations. No combat or replay.", 100028, image=True),
            ExtensionTool("observe_regions", "Capture named window crops. Set landmarks to start a 30 s baseline; compare_to resamples the foreground and returns only changed crops, or requests fresh visual evidence. No input ID.", 100009, "capture", read_only=True, image=True),
            ExtensionTool("operation_status", "Look up a finished checked action by its original frame ID under the same active lease. Unknown is never permission to replay.", 100010, "control", read_only=True),
            ExtensionTool("operation_history", "Read recent checked-action receipts for the current lease in this server instance, newest first. No images or item text.", 100011, "control", read_only=True),
            ExtensionTool("hover_scan", "Hover 1–20 points without clicks, keys or clipboard access. guard_mode: strict checks pixels, relaxed warns on target drift, off skips pixel guards. Check image_status. Direct calls only.", 100015, image=True),
            ExtensionTool("operation_cancel", "Stop an active scan before the next point using its original frame ID. Does not undo input. Direct calls only.", 100016, "control"),
            ExtensionTool("operation_results", "Read live scan details by frame_id and lease, or approved history by operation_id. Historical data cannot authorize input.", 100017, "control", read_only=True, image=True),
            ExtensionTool("pan_checked", "Drag once and require two unique observed landmarks to agree on a nonzero displacement. Use the returned fresh frame only on success.", 100018, image=True),
            ExtensionTool("read_regions", "Read named or explicit regions locally. Unknown text is not zero.", 100030, "capture", read_only=True, image=True, policy=_VISION_POLICY),
            ExtensionTool("wait_for_state", "Wait for observed UI conditions without sending or repeating input.", 100031, "capture", read_only=True, policy=_VISION_POLICY),
            ExtensionTool("window_routing", "Inspect foreground, visual obstruction and actual mouse recipient without activation.", 100037, "window", read_only=True,
                          policy=AddedToolPolicy("winact_mcp.tools.windows", "checked opt-in", "no input", "additive routing diagnostics", "Windows")),
        ),
    ),
    BuiltinExtension(
        "inventory", includes=("checked",), policy=_FRAME_POLICY, desktop_install=True,
        tools=(
            ExtensionTool("move_verified", "One drag or pick/place. Direct poe2 verifies both copies and the held sprite. Use recover with continuation_id, or recover_pending with the original operation ID and a fresh frame for opted-in equipment moves. Never replay pickup.", 100008, image=True),
            ExtensionTool("plan_inventory", "Dry run on one grid. Sort known footprints by class and required level (missing first). Check temporary moves and conservation. No input.", 100012, "analysis", read_only=True, policy=_offline("winact_mcp.extensions.grid")),
            ExtensionTool("grid_scan", "12x12 or 24x24 stash, or manual 12x5 inventory. Supply empty_reference and outline_rgb for occupancy. Pass changed_points to inspect_many.", 100020, "analysis", read_only=True),
            ExtensionTool("inventory_diff", "Compare grid observations. Use summary=true for counts and targeted inspection. Pixels cannot prove item identity or hidden properties.", 100032, "analysis", read_only=True),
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
            ExtensionTool("poe2_character_snapshot", "Read live character values and check constraints across requested weapon sets.", 100033, "analysis", image=True),
            ExtensionTool("poe2_skills_snapshot", "Read skill rows across pages, reporting missing or uncertain values.", 100034, "analysis", image=True),
            ExtensionTool("poe2_passive_snapshot", "Inspect passive nodes and compare with a plan without spending gold.", 100035, "analysis", image=True),
            ExtensionTool("poe2_try_equipment", "Check equipment requirements and outcomes. Stop on uncertain cursor or item identity.", 100036, image=True),
            ExtensionTool("poe2_currency_status", "Reconcile one currency application with its click receipt, stack, socket count and application indicator. Read only; never retry a spend.", 100038, "analysis", read_only=True),
        ),
    ),
    BuiltinExtension(
        "gw2", includes=("checked",), desktop_install=True,
        policy=AddedToolPolicy("winact_mcp.tools.gw2", "opt-in full or gw2 profile",
                               "explicit opt-in; telemetry never authorizes input; launch requires policy and allowlist",
                               "additive GW2 observations", "Windows and GW2"),
        tools=(
            ExtensionTool("gw2_state", "Read fresh PID-bound MumbleLink XYZ metres, avatar and camera courses and UI flags. No input.", 100039, "analysis", read_only=True),
            ExtensionTool("gw2_turn_sample", "Sample before, turned and stepped phases with a fresh crop. Compare avatar, camera and actual displacement.", 100040, "capture", read_only=True, image=True),
            ExtensionTool("gw2_launch", "Request Steam App 1284210 once through allowlisted Steam.exe. Does not establish game readiness.", 100041),
            ExtensionTool("gw2_route_record", "Record a manual walk in sections; mark jumps, mounts and transitions. No input.", 100042, "analysis"),
            ExtensionTool("gw2_route_plan", "Select recorded sections by destination, waypoint availability, mounts and exclusion zones.", 100043, "analysis", read_only=True),
            ExtensionTool("gw2_route_guidance", "Report progress, deviation and arrival evidence without moving the player.", 100044, "analysis", read_only=True),
            ExtensionTool("gw2_route_export", "Export recorded sections as a Blish HUD Pathing pack.", 100045, "analysis", read_only=True),
            ExtensionTool("gw2_hud", "Read calibrated combat or Skyscale indicators from one foreground frame. Hidden is unknown, not zero.", 100046, "capture", read_only=True, image=True),
            ExtensionTool("gw2_wait_transition", "Wait for destination evidence and playable HUD; loading text alone is insufficient.", 100047, "capture", read_only=True, image=True),
            ExtensionTool("gw2_trading_post_review", "Review paired Trading Post fields after blur, quantity, price ceiling and offer tiers. Never buys.", 100048, "capture", read_only=True, image=True),
            ExtensionTool("gw2_upgrade_review", "Compare slot selection and replacement warning before confirmation. Never upgrades.", 100049, "capture", read_only=True, image=True),
            ExtensionTool("gw2_slots_review", "Compare both slots, panel and filters; hidden items are not empty slots.", 100050, "capture", read_only=True, image=True),
            ExtensionTool("gw2_preview_review", "Compare preview model and window position against calibrated views.", 100051, "capture", read_only=True, image=True),
            ExtensionTool("gw2_scene_probe", "Estimate approaching textures in two foreground crops during manual forward motion. No input or proof of clearance.", 100052, "capture", read_only=True),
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
SEMANTIC_MUTATIONS = frozenset(tool.name for tool in BUILTIN_EXTENSIONS["semantic_actions"].tools if not tool.read_only)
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
        if name == "semantic" and "semantic_actions" in enabled:
            # Its parent enforces both desktop and stdio for this dependency.
            continue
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
    "SEMANTIC_MUTATIONS",
    "TOOL_PROFILES",
    "validate_extension_mode",
]
