from __future__ import annotations

import asyncio
import csv
from pathlib import Path

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Tool

from winact_mcp.contract import EXPOSURE_MODE_CONFIGS, build_manifest, canonical_json
from winact_mcp.registry import ALL_TOOL_SPECS, TOOL_SPECS
from winact_mcp.server import AppConfig, create_app

def _expected_count(mode: str) -> int:
    from winact_mcp.extensions import COMPACT_PROFILES
    from winact_mcp.registry import exposed_specs

    cfg = EXPOSURE_MODE_CONFIGS[mode]
    return len(exposed_specs(tool_profile=cfg.tool_profile, enabled_extensions=cfg.enabled_extensions,
                             include_guarded=cfg.include_guarded)) + int(cfg.tool_profile in COMPACT_PROFILES)


async def _list(config: AppConfig) -> list[Tool]:
    app = create_app(config)
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
    return list(listed.tools)


def _migration_matrix_rows() -> list[dict[str, str]]:
    matrix_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "winact_mcp"
        / "data"
        / "migration-matrix.csv"
    )
    with matrix_path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_manifest_matches_registry_and_matrix() -> None:
    manifest = build_manifest()
    tools = manifest["tools"]

    names = [row["name"] for row in tools]
    assert len(set(names)) == len(tools) == len(ALL_TOOL_SPECS)

    specs_by_name = {spec.name: spec for spec in ALL_TOOL_SPECS}
    assert set(names) == set(specs_by_name)
    for row in tools:
        spec = specs_by_name[row["name"]]
        assert row["order"] == spec.source_line
        assert row["exposure"] == spec.exposure
        assert row["extension_gate"] == spec.extension_gate

    matrix_rows = _migration_matrix_rows()
    assert len(matrix_rows) == 52
    matrix_names = {row["tool_name"] for row in matrix_rows}
    assert matrix_names == {spec.name for spec in TOOL_SPECS}


def test_manifest_build_is_deterministic() -> None:
    assert canonical_json(build_manifest()) == canonical_json(build_manifest())


def test_compact_profiles_are_captured_in_compatibility_manifest() -> None:
    manifest = build_manifest()
    for mode in ("desktop", "observe", "poe2", "gw2", "wow_profile", "diagnostics"):
        assert len(manifest["exposure_modes"][mode]) == _expected_count(mode)


def test_live_server_matches_manifest_all_modes() -> None:
    manifest = build_manifest()
    exposure_modes = manifest["exposure_modes"]

    assert set(exposure_modes) == set(EXPOSURE_MODE_CONFIGS)

    for mode, config in EXPOSURE_MODE_CONFIGS.items():
        live_tools = asyncio.run(_list(config))
        expected_count = _expected_count(mode)
        assert len(live_tools) == expected_count

        manifest_entries = exposure_modes[mode]
        assert len(manifest_entries) == expected_count

        live_ordered = [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.inputSchema,
                "outputSchema": tool.outputSchema,
            }
            for tool in live_tools
        ]
        assert live_ordered == manifest_entries
        assert [entry["name"] for entry in live_ordered] == [
            entry["name"] for entry in manifest_entries
        ]


def test_native_behavior_mode_has_no_manifest_or_schema_expansion() -> None:
    manifest = build_manifest()
    default_entries = manifest["exposure_modes"]["default"]
    native_entries = manifest["exposure_modes"]["native"]

    assert native_entries == default_entries
    assert len(manifest["tools"]) == len(ALL_TOOL_SPECS)
    assert {entry["name"] for entry in native_entries} <= {
        entry["name"] for entry in manifest["tools"]
    }
