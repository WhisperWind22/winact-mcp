"""Canonical compatibility contract manifest builder.

Assembles the full public contract, including additive tools, from two sources:
the static ``registry.ALL_TOOL_SPECS`` rows (names, order, exposure, gates) and
live FastMCP introspection across every exposure mode (per-tool input/output
schemas, live registration order). Never hand-lists tool names.
"""

from __future__ import annotations

import asyncio
import json
from importlib import resources
from typing import Any, get_args

from mcp.shared.memory import create_connected_server_and_client_session

from .extensions import BUILTIN_EXTENSIONS
from .registry import ALL_TOOL_SPECS, ToolSpec
from .schemas import (
    BINARY_TOOL_RESULT_OUTPUT_SCHEMA,
    IMAGE_TOOL_RESULT_OUTPUT_SCHEMA,
    TOOL_RESULT_OUTPUT_SCHEMA,
    ResultStatus,
)
from .server import AppConfig, create_app

MANIFEST_VERSION = 1
MANIFEST_RESOURCE = "compatibility-manifest.json"

EXPOSURE_MODE_CONFIGS: dict[str, AppConfig] = {
    "default": AppConfig(),
    "unguarded": AppConfig(include_guarded=False),
    # Preserve individual compatibility snapshots for the migration-matrix gates.
    **{
        ext.name: AppConfig(enabled_extensions=frozenset({ext.name}))
        for ext in BUILTIN_EXTENSIONS.values() if ext.policy is None
    },
    "all": AppConfig(enabled_extensions=frozenset(
        ext.name for ext in BUILTIN_EXTENSIONS.values() if ext.supports_dual
    )),
    "desktop": AppConfig(tool_profile="desktop"),
    "poe2": AppConfig(tool_profile="poe2"),
    "gw2": AppConfig(tool_profile="gw2"),
    "wow_profile": AppConfig(tool_profile="wow"),
    "diagnostics": AppConfig(tool_profile="diagnostics"),
    "observe": AppConfig(tool_profile="observe"),
    **{
        f"{ext.name}_{ext.required_transport}": AppConfig(
            transport=ext.required_transport, tool_profile=ext.profile,
            enabled_extensions=frozenset({ext.name}),
        )
        for ext in BUILTIN_EXTENSIONS.values() if ext.required_transport
    },
}


def _static_rows() -> list[dict[str, Any]]:
    """Pull static per-tool rows from ``ALL_TOOL_SPECS`` — no re-derivation."""
    rows: list[dict[str, Any]] = []
    for spec in ALL_TOOL_SPECS:
        rows.append(_static_row(spec))
    return rows


def _static_row(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "order": spec.source_line,
        "category": spec.category,
        "exposure": spec.exposure,
        "extension_gate": spec.extension_gate,
        "extension_behavior_gate": spec.extension_behavior_gate,
        "output_schema_status": spec.output_schema_status,
        "security_gate": spec.security_gate,
        "annotations": dict(spec.annotations),
    }


async def _mode_tools(config: AppConfig) -> list[dict[str, Any]]:
    """Introspect one exposure mode's live registration order and schemas."""
    app = create_app(config)
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.inputSchema,
            "outputSchema": tool.outputSchema,
        }
        for tool in listed.tools
    ]


def _output_schemas() -> dict[str, dict[str, Any]]:
    return {
        "structured_content_v1": dict(TOOL_RESULT_OUTPUT_SCHEMA),
        "binary_payload_explicit": dict(BINARY_TOOL_RESULT_OUTPUT_SCHEMA),
        "mcp_image_explicit": dict(IMAGE_TOOL_RESULT_OUTPUT_SCHEMA),
    }


def build_manifest() -> dict[str, Any]:
    """Build the canonical, deterministic compatibility manifest dict.

    Combines static registry rows with live per-exposure-mode introspection
    (input/output schemas, live registration order) so the manifest captures
    what the CSV+registry alone cannot represent.
    """
    exposure_modes = {
        mode: asyncio.run(_mode_tools(config))
        for mode, config in EXPOSURE_MODE_CONFIGS.items()
    }
    return {
        "manifest_version": MANIFEST_VERSION,
        "expected_tool_count": len(ALL_TOOL_SPECS),
        "result_status_values": sorted(get_args(ResultStatus)),
        "output_schemas": _output_schemas(),
        "tools": _static_rows(),
        "exposure_modes": exposure_modes,
    }


def canonical_json(manifest: dict[str, Any]) -> str:
    """Serialize the manifest deterministically (byte-identical round trips)."""
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def load_committed_manifest() -> dict[str, Any]:
    """Load the committed ``compatibility-manifest.json`` package data file."""
    resource = resources.files("winact_mcp.data").joinpath(MANIFEST_RESOURCE)
    try:
        text = resource.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            "committed compatibility manifest not found at "
            "src/winact_mcp/data/compatibility-manifest.json — "
            "it is generated and committed by Plan 03"
        ) from exc
    return json.loads(text)


__all__ = [
    "EXPOSURE_MODE_CONFIGS",
    "MANIFEST_VERSION",
    "build_manifest",
    "canonical_json",
    "load_committed_manifest",
]
