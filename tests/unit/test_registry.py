from __future__ import annotations

import csv
from pathlib import Path

import pytest

from winact_mcp.extensions import EXTENSION_COMPATIBILITY_METADATA
from winact_mcp.registry import (
    EXPECTED_TOOL_COUNT,
    TOOL_SPECS,
    build_tool_specs,
    exposed_specs,
    get_tool_spec,
    normalize_extension_names,
    reconcile_with_public_matrix,
)

PACKAGE_MATRIX = Path(__file__).resolve().parents[2] / "src" / "winact_mcp" / "data" / "migration-matrix.csv"


def test_registry_reconciles_exactly_with_packaged_matrix_names() -> None:
    rows = list(csv.DictReader(PACKAGE_MATRIX.open()))
    assert len(rows) == EXPECTED_TOOL_COUNT == 52
    assert len({row["tool_name"] for row in rows}) == 52
    assert [spec.name for spec in TOOL_SPECS] == [row["tool_name"] for row in rows]
    assert reconcile_with_public_matrix()["pass"] is True


def test_tool_specs_include_required_policy_and_output_metadata() -> None:
    screenshot = get_tool_spec("screenshot")
    assert screenshot.output_schema_status == "mcp_image_explicit"
    assert screenshot.extension_behavior_gate == "native"
    assert screenshot.extension_gate is None
    assert screenshot.policy_metadata["annotations_are_advisory_only"] is True
    get_file = get_tool_spec("get_file")
    assert get_file.exposure == "guarded"
    assert get_file.annotations["open_world"] is True
    assert "allowed-root" in get_file.security_gate


def test_default_exposure_excludes_only_disabled_extension_tools() -> None:
    default_names = {spec.name for spec in exposed_specs()}
    assert "session_metrics" in default_names
    assert {"wow_drag_drop", "play_script", "ufo_run"}.isdisjoint(default_names)
    assert {"get_file", "set_clipboard", "launch_app", "window_close"} <= default_names
    wow_names = {spec.name for spec in exposed_specs(enabled_extensions=["game"])}
    assert "wow_drag_drop" in wow_names
    assert "play_script" in wow_names
    assert "ufo_run" not in wow_names
    all_names = {spec.name for spec in exposed_specs(enabled_extensions=["wow", "ufo"])}
    assert all_names - default_names == {"play_script", "wow_drag_drop", "ufo_run"}


def test_extension_aliases_are_canonical_and_fail_closed() -> None:
    assert normalize_extension_names(["game", "WoW", "native"]) == frozenset(
        {"wow", "native"}
    )
    with pytest.raises(ValueError, match="unknown extension"):
        normalize_extension_names(["games"])


def test_transitive_opt_in_does_not_authorize_sibling_games(monkeypatch) -> None:
    # A client of the public compatibility dictionary cannot grant extra tools.
    monkeypatch.setitem(EXTENSION_COMPATIBILITY_METADATA["inventory"], "includes", ["wow"])
    assert normalize_extension_names([" POE2 ", "checked"]) == {"poe2", "inventory", "checked"}
    assert normalize_extension_names(["game"]) == {"wow"}
    assert normalize_extension_names(["game", "poe2"]) == {"wow", "poe2", "inventory", "checked"}


def test_semantic_metadata_matches_only_the_opted_in_observe_surface() -> None:
    metadata = EXTENSION_COMPATIBILITY_METADATA["semantic"]
    observe = {spec.name for spec in exposed_specs(tool_profile="observe")}
    specs = exposed_specs(tool_profile="observe", enabled_extensions=("semantic", "poe2", "game"))
    added = [spec.name for spec in specs if spec.name not in observe]
    assert added == metadata["mcp_tool_names"] == ["ui_snapshot", "ui_find", "ui_read"]


def test_duplicate_or_drifted_matrix_is_rejected() -> None:
    rows = [
        {
            "source_line": "1",
            "tool_name": "server_info",
            "category": "core",
            "target_module": "winact_mcp.core",
            "default_exposure": "enabled read/diagnostic",
            "required_extra_or_config": "none beyond base config",
            "output_mode": "json string",
            "security_gate": "read-only or diagnostics",
            "compatibility_notes": "preserve",
            "status": "inventoried",
        }
    ]
    with pytest.raises(ValueError, match="expected 52"):
        build_tool_specs(rows)
