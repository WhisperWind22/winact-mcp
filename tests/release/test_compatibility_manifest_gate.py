from __future__ import annotations

from pathlib import Path

import pytest

import release_checks


def test_check_compatibility_manifest_passes_against_committed_snapshot() -> None:
    release_checks.check_compatibility_manifest(Path("."))


def test_check_compatibility_manifest_raises_on_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    import winact_mcp.contract as contract

    def fake_load_committed_manifest() -> dict[str, object]:
        live = contract.build_manifest()
        mutated = dict(live)
        mutated["expected_tool_count"] = -1
        return mutated

    monkeypatch.setattr(contract, "load_committed_manifest", fake_load_committed_manifest)

    with pytest.raises(release_checks.ReleaseGateError, match="compatibility manifest drift"):
        release_checks.check_compatibility_manifest(Path("."))


def test_release_gate_keeps_native_behavior_inside_the_committed_52_tool_contract() -> None:
    import winact_mcp.contract as contract

    release_checks.check_compatibility_manifest(Path("."))
    manifest = contract.build_manifest()
    assert len(manifest["tools"]) == manifest["expected_tool_count"]
    assert manifest["exposure_modes"]["native"] == manifest["exposure_modes"]["default"]
