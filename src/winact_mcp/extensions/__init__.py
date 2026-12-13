"""Optional extension metadata; extension runtimes are not imported here."""

from __future__ import annotations

from typing import Any

CANONICAL_EXTENSION_NAMES = ("wow", "ufo", "native")
EXTENSION_ALIASES = {"game": "wow"}
NATIVE_BEHAVIOR_NAMES = ("screenshot", "capture_diagnostics", "record_region")
EXTENSION_COMPATIBILITY_METADATA: dict[str, dict[str, Any]] = {
    "wow": {
        "canonical_name": "wow",
        "aliases": ["game"],
        "mcp_tool_names": ["wow_drag_drop", "play_script"],
        "canonical_examples_only": True,
    },
    "ufo": {
        "canonical_name": "ufo",
        "aliases": [],
        "mcp_tool_names": ["ufo_run"],
    },
    "native": {
        "canonical_name": "native",
        "aliases": [],
        "adds_mcp_tool_names": False,
        "mcp_tool_names": [],
        "behavior_backend_gate_for": list(NATIVE_BEHAVIOR_NAMES),
        "alternate_behavior_for": list(NATIVE_BEHAVIOR_NAMES),
        "compatibility_note": (
            "Native is an optional backend/behavior gate for existing capture tools; "
            "it does not add standalone legacy MCP tool names."
        ),
    },
}

__all__ = [
    "CANONICAL_EXTENSION_NAMES",
    "EXTENSION_ALIASES",
    "EXTENSION_COMPATIBILITY_METADATA",
    "NATIVE_BEHAVIOR_NAMES",
]
