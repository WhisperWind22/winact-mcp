"""Deterministic tool registry reconciled from the public migration matrix."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from graphlib import TopologicalSorter
from importlib import resources
from typing import Any, Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations

from .extensions import (
    BUILTIN_EXTENSIONS,
    COMPACT_PROFILES,
    TOOL_PROFILES,
    ExtensionGate,
)
from .schemas import (
    BINARY_TOOL_RESULT_OUTPUT_SCHEMA,
    IMAGE_TOOL_RESULT_OUTPUT_SCHEMA,
    TOOL_RESULT_OUTPUT_SCHEMA,
)

ExposureKind = Literal["default", "guarded", "extension"]
OutputSchemaStatus = Literal[
    "structured_content_v1",
    "binary_payload_explicit",
    "mcp_image_explicit",
]

MATRIX_RESOURCE = "migration-matrix.csv"
EXPECTED_TOOL_COUNT = 52
_MATRIX_OWNERS = {
    tool.name: ext.name
    for ext in BUILTIN_EXTENSIONS.values() if ext.policy is None
    for tool in ext.tools
}
_BEHAVIOR_GATES = {
    name: ext.name for ext in BUILTIN_EXTENSIONS.values() for name in ext.behavior_for
}
_OBSERVE_TOOLS = frozenset({
    "session_metrics",
    "server_info", "screen_info", "screenshot", "uia_snapshot", "window_list",
    "active_window", "hit_test", "input_status", "control_lease_status",
})
_DESKTOP_TOOLS = _OBSERVE_TOOLS | frozenset({
    "click", "drag", "type_text", "hotkey", "scroll", "tap",
    "stop_all_input", "control_lease_acquire", "control_lease_release",
    "batch", "sleep", "launch_app", "window_activate", "window_close",
    "window_restore", "window_minimize",
})
_GAME_TOOLS = frozenset({
    "session_metrics",
    "server_info", "window_list", "active_window", "window_activate", "input_status", "tap",
    "control_lease_status", "control_lease_acquire", "control_lease_release", "stop_all_input",
})
_PROFILE_TOOLS = {
    "observe": _OBSERVE_TOOLS,
    "desktop": _DESKTOP_TOOLS,
    "poe2": _GAME_TOOLS,
    "gw2": _GAME_TOOLS,
    "wow": _GAME_TOOLS | {
        "screen_info", "screenshot", "hit_test", "click", "hotkey", "scroll",
        "mouse_move_relative",
    },
    "diagnostics": frozenset({
        "server_info", "screen_info", "capture_diagnostics", "input_status",
        "control_lease_status", "diagnostics_log_status", "diagnostics_log_tail",
        "diagnostics_metrics", "session_metrics",
    }),
}
_TOOL_MODULE_BY_CATEGORY = {
    "capture": "winact_mcp.tools.observe",
    "clipboard": "winact_mcp.tools.clipboard",
    "control": "winact_mcp.tools.input",
    "core": "winact_mcp.tools.automation",
    "diagnostics": "winact_mcp.tools.diagnostics",
    "filesystem": "winact_mcp.tools.files",
    "input": "winact_mcp.tools.input",
    "ocr": "winact_mcp.tools.observe",
    "vision": "winact_mcp.tools.observe",
    "window": "winact_mcp.tools.windows",
}


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Stable public registry row for one migrated MCP tool name."""

    name: str
    category: str
    module: str
    handler_module: str
    source_line: int
    default_exposure: str
    exposure: ExposureKind
    extension_gate: ExtensionGate | None
    extension_behavior_gate: ExtensionGate | None
    output_mode: str
    output_schema_status: OutputSchemaStatus
    annotations: dict[str, bool]
    security_gate: str
    compatibility_status: str
    migration_status: str
    required_extra_or_config: str

    @property
    def output_schema(self) -> dict[str, Any] | None:
        """Return the FastMCP outputSchema for structured outputs."""
        if self.output_schema_status == "structured_content_v1":
            return dict(TOOL_RESULT_OUTPUT_SCHEMA)
        if self.output_schema_status == "binary_payload_explicit":
            return dict(BINARY_TOOL_RESULT_OUTPUT_SCHEMA)
        return dict(IMAGE_TOOL_RESULT_OUTPUT_SCHEMA)

    @property
    def mcp_annotations(self) -> ToolAnnotations:
        """Build advisory MCP annotations; never used as authorization."""
        from mcp.types import ToolAnnotations

        return ToolAnnotations(
            readOnlyHint=self.annotations.get("read_only"),
            destructiveHint=self.annotations.get("destructive"),
            idempotentHint=self.annotations.get("idempotent"),
            openWorldHint=self.annotations.get("open_world"),
        )

    @property
    def policy_metadata(self) -> dict[str, Any]:
        """Explicit policy metadata separate from advisory annotations."""
        return {
            "security_gate": self.security_gate,
            "exposure": self.exposure,
            "extension_gate": self.extension_gate,
            "extension_behavior_gate": self.extension_behavior_gate,
            "annotations_are_advisory_only": True,
        }


def _extension_choices() -> dict[str, frozenset[str]]:
    """Resolve each opt-in once; cycles and ambiguous aliases are catalog errors."""
    dependencies = {ext.name: ext.includes for ext in BUILTIN_EXTENSIONS.values()}
    choices: dict[str, frozenset[str]] = {}
    for name in TopologicalSorter(dependencies).static_order():
        ext = BUILTIN_EXTENSIONS[name]
        enabled = frozenset({name}).union(*(choices[dep] for dep in ext.includes))
        for key in (name, *ext.aliases):
            if key in choices:
                raise ValueError(f"duplicate extension name or alias: {key}")
            choices[key] = enabled
    return choices


_EXTENSION_CHOICES = _extension_choices()
# A game profile is itself an opt-in. Its dependency closure is also its ceiling.
_COMPACT_GATES = {
    profile: _EXTENSION_CHOICES.get(profile, frozenset())
    for profile in COMPACT_PROFILES
}


def normalize_extension_names(
    values: Iterable[str] | None = None, *, tool_profile: str = "full",
) -> frozenset[str]:
    """Resolve aliases and dependencies, including the profile's explicit opt-in."""
    enabled: set[str] = set()
    for value in values or ():
        text = str(value).strip().casefold()
        if not text:
            continue
        if text not in _EXTENSION_CHOICES:
            raise ValueError(f"unknown extension gate: {value}")
        enabled.update(_EXTENSION_CHOICES[text])
    if tool_profile in _COMPACT_GATES:
        # Keep restricted requests visible to validate_extension_mode: an invalid
        # semantic invocation must fail rather than silently launching a server.
        gates = _COMPACT_GATES[tool_profile]
        if not enabled:
            return gates
        return gates.union(name for name in enabled if BUILTIN_EXTENSIONS[name].required_transport)
    return frozenset(enabled)


def _matrix_text() -> str:
    return (
        resources.files("winact_mcp.data")
        .joinpath(MATRIX_RESOURCE)
        .read_text(encoding="utf-8")
    )


def _annotations_for(row: Mapping[str, str]) -> dict[str, bool]:
    security = row["security_gate"].casefold()
    category = row["category"].casefold()
    default = row["default_exposure"].casefold()
    destructive = "destructive" in security or row["tool_name"] in _MATRIX_OWNERS or row["tool_name"] in {
        "set_clipboard",
        "launch_app",
        "window_close",
        "key_down",
        "type_text",
        "click",
        "drag",
        "hotkey",
        "scroll",
        "tap",
        "mouse_move_relative",
    }
    read_only = (
        "read/diagnostic" in default
        and not destructive
        and category not in {"input", "clipboard", "filesystem"}
    )
    return {
        "read_only": read_only,
        "destructive": destructive,
        "idempotent": read_only or row["tool_name"].endswith("status"),
        "open_world": category in {"filesystem", "ufo"} or "launch" in row["tool_name"],
    }


def _exposure_for(row: Mapping[str, str]) -> ExposureKind:
    if row["default_exposure"] == "disabled-or-guarded by default":
        return "guarded"
    return "default"


def _schema_status_for(row: Mapping[str, str]) -> OutputSchemaStatus:
    mode = row["output_mode"].casefold()
    if "mcp image" in mode:
        return "mcp_image_explicit"
    if "binary" in mode or "list payload" in mode:
        return "binary_payload_explicit"
    return "structured_content_v1"


def _spec_from_row(row: Mapping[str, str]) -> ToolSpec:
    name = row["tool_name"].strip()
    category = row["category"].strip()
    owner = _MATRIX_OWNERS.get(name)
    module = row["target_module"].strip()
    return ToolSpec(
        name=name,
        category=category,
        module=module,
        handler_module=f"winact_mcp.extensions.{owner}" if owner else _TOOL_MODULE_BY_CATEGORY[category],
        source_line=int(row["source_line"]),
        default_exposure=row["default_exposure"].strip(),
        exposure="extension" if owner else _exposure_for(row),
        extension_gate=owner,
        extension_behavior_gate=_BEHAVIOR_GATES.get(name),
        output_mode=row["output_mode"].strip(),
        output_schema_status=_schema_status_for(row),
        annotations=_annotations_for(row),
        security_gate=row["security_gate"].strip(),
        compatibility_status=row["compatibility_notes"].strip(),
        migration_status=row["status"].strip(),
        required_extra_or_config=row["required_extra_or_config"].strip(),
    )


def load_public_migration_rows() -> list[dict[str, str]]:
    """Load the packaged public machine-readable migration matrix."""
    return list(csv.DictReader(_matrix_text().splitlines()))


def build_tool_specs(
    rows: Iterable[Mapping[str, str]] | None = None,
) -> tuple[ToolSpec, ...]:
    """Build deterministic ToolSpec objects and fail on drift/duplicates."""
    source_rows = list(rows) if rows is not None else load_public_migration_rows()
    specs = tuple(_spec_from_row(row) for row in source_rows)
    names = [spec.name for spec in specs]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate tool names in migration matrix: {duplicates}")
    if len(specs) != EXPECTED_TOOL_COUNT:
        raise ValueError(f"expected {EXPECTED_TOOL_COUNT} tools, found {len(specs)}")
    return tuple(sorted(specs, key=lambda spec: spec.source_line))


TOOL_SPECS: tuple[ToolSpec, ...] = build_tool_specs()

# The historical migration matrix stays at 52 rows. New tools have their own
# specs rather than pretending they were part of that frozen source inventory.
ADDITIONAL_TOOL_SPECS: tuple[ToolSpec, ...] = tuple(
    ToolSpec(
        name=name, category="security", module="winact_mcp.tools.uac",
        handler_module="winact_mcp.tools.uac", source_line=100000 + index,
        default_exposure="disabled-or-guarded by default", exposure="guarded",
        extension_gate=None, extension_behavior_gate=None,
        output_mode="MCP Image" if name == "uac_inspect" else "json string",
        output_schema_status="mcp_image_explicit" if name == "uac_inspect" else "structured_content_v1",
        annotations={"read_only": name == "uac_inspect", "destructive": name == "uac_respond",
                     "idempotent": False, "open_world": False},
        security_gate="explicit broker opt-in; inspected expiring prompt; force required for response",
        compatibility_status="additive UAC consent API", migration_status="added",
        required_extra_or_config="signed frozen executable and protected SYSTEM broker task",
    )
    for index, name in enumerate(("uac_inspect", "uac_respond"))
) + (
    ToolSpec(
        name="session_metrics", category="diagnostics", module="winact_mcp.tools.session",
        handler_module="winact_mcp.tools.session", source_line=100029, default_exposure="enabled",
        exposure="default", extension_gate=None, extension_behavior_gate=None,
        output_mode="json string", output_schema_status="structured_content_v1",
        annotations={"read_only": True, "destructive": False, "idempotent": False, "open_world": False},
        security_gate="aggregate counters; operation details require the same active lease",
        compatibility_status="additive runtime metrics", migration_status="added",
        required_extra_or_config="none",
    ),
)


def _added_extension_specs() -> tuple[ToolSpec, ...]:
    specs: list[ToolSpec] = []
    for ext in BUILTIN_EXTENSIONS.values():
        for tool in ext.tools:
            policy = tool.policy or ext.policy
            if policy is None:
                continue
            if tool.order is None:
                raise ValueError(f"missing registration order: {tool.name}")
            specs.append(ToolSpec(
                name=tool.name, category=tool.category, module=policy.handler_module,
                handler_module=policy.handler_module, source_line=tool.order,
                default_exposure=policy.default_exposure,
                exposure="guarded" if tool.name == "gw2_launch" else "extension",
                extension_gate=ext.name, extension_behavior_gate=None,
                output_mode="MCP Image" if tool.image else "json string",
                output_schema_status="mcp_image_explicit" if tool.image else "structured_content_v1",
                annotations={"read_only": tool.read_only, "destructive": not tool.read_only,
                             "idempotent": False, "open_world": False},
                security_gate=policy.security_gate,
                compatibility_status=policy.compatibility_status, migration_status="added",
                required_extra_or_config=f"{policy.requires}; --extension {ext.name}",
            ))
    return tuple(sorted(specs, key=lambda spec: spec.source_line))


ALL_TOOL_SPECS = TOOL_SPECS + ADDITIONAL_TOOL_SPECS + _added_extension_specs()
_SPECS_BY_NAME = {spec.name: spec for spec in ALL_TOOL_SPECS}
if len(_SPECS_BY_NAME) != len(ALL_TOOL_SPECS):
    raise ValueError("duplicate public tool name")
_PUBLIC_TOOL_NAMES = tuple(_SPECS_BY_NAME)


def get_tool_spec(name: str) -> ToolSpec:
    """Return one ToolSpec by stable public tool name."""
    return _SPECS_BY_NAME[name]


def public_tool_names() -> tuple[str, ...]:
    """Return immutable registry metadata for collision validation only."""
    return _PUBLIC_TOOL_NAMES


def exposed_specs(
    *, enabled_extensions: Iterable[str] | None = None, include_guarded: bool = True,
    tool_profile: str = "full",
) -> tuple[ToolSpec, ...]:
    """Return specs visible for a config profile.

    Guarded core tools stay registerable with explicit policy metadata. Disabled
    optional extension tools are excluded until their canonical gate is enabled.
    """
    return select_tool_specs(
        normalize_extension_names(enabled_extensions, tool_profile=tool_profile),
        include_guarded=include_guarded, tool_profile=tool_profile,
    )


def select_tool_specs(
    enabled: frozenset[str], *, include_guarded: bool, tool_profile: str,
) -> tuple[ToolSpec, ...]:
    """Apply profile and policy filters to already resolved extension names."""
    if tool_profile not in TOOL_PROFILES:
        raise ValueError(f"unknown tool profile: {tool_profile}")
    selected = None if tool_profile == "full" else _PROFILE_TOOLS[tool_profile]
    gates = _COMPACT_GATES.get(tool_profile)
    if tool_profile == "desktop" and "semantic_actions" in enabled:
        gates = _EXTENSION_CHOICES["semantic_actions"]
    elif gates is None:
        gates = frozenset(name for name in enabled if BUILTIN_EXTENSIONS[name].profile == tool_profile)
    result: list[ToolSpec] = []
    for spec in ALL_TOOL_SPECS:
        gate = spec.extension_gate
        if gate is not None:
            if gate not in gates:
                continue
        elif selected is not None and spec.name not in selected:
            continue
        if spec.exposure == "guarded" and not include_guarded:
            continue
        result.append(spec)
    return tuple(result)


def reconcile_with_public_matrix(
    specs: Iterable[ToolSpec] = TOOL_SPECS,
) -> dict[str, Any]:
    """Return deterministic reconciliation details for tests/evidence."""
    matrix_rows = load_public_migration_rows()
    row_names = [row["tool_name"] for row in matrix_rows]
    spec_names = [spec.name for spec in specs]
    return {
        "matrix_rows": len(matrix_rows),
        "specs": len(spec_names),
        "duplicates": sorted({name for name in row_names if row_names.count(name) > 1}),
        "missing_from_specs": sorted(set(row_names) - set(spec_names)),
        "extra_specs": sorted(set(spec_names) - set(row_names)),
        "pass": len(matrix_rows) == EXPECTED_TOOL_COUNT
        and len(spec_names) == EXPECTED_TOOL_COUNT
        and len(set(row_names)) == EXPECTED_TOOL_COUNT
        and set(row_names) == set(spec_names),
    }


__all__ = [
    "EXPECTED_TOOL_COUNT",
    "ExtensionGate",
    "ExposureKind",
    "OutputSchemaStatus",
    "TOOL_SPECS",
    "TOOL_PROFILES",
    "ToolSpec",
    "build_tool_specs",
    "exposed_specs",
    "get_tool_spec",
    "load_public_migration_rows",
    "normalize_extension_names",
    "public_tool_names",
    "reconcile_with_public_matrix",
    "select_tool_specs",
]
