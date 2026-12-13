"""Portable contracts for the Phase 5 scenario corpus and normalizer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.desktop_e2e.models import (
    TERMINAL_OUTCOME_TAXONOMY_V1,
    TerminalReasonV1,
    TerminalStatusV1,
    load_scenario_corpus,
)
from tests.desktop_e2e.normalizer import (
    diff_normalized_observations,
    normalize_observation,
)


CORPUS_PATH = (
    Path(__file__).resolve().parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
)

_REQUIRED_SCENARIOS = {
    "transport-streamable-http-discovery",
    "transport-sse-discovery",
    "input-click",
    "input-generic-drag",
    "input-unicode-bmp",
    "input-unicode-supplementary",
    "uia-snapshot",
    "capture-explicit",
    "clipboard-lifecycle",
    "sidecar-timeout-reset",
    "coordinates-mixed-dpi-negative-origin",
    "topology-change-unavailable",
    "state-normal",
    "state-elevated",
    "state-locked",
    "state-rdp",
    "state-unavailable",
    "recovery-injected-failure",
}

_REQUIRED_COVERAGE_GROUPS = {
    "transport",
    "input",
    "uia",
    "capture",
    "clipboard",
    "sidecar",
    "coordinates",
    "topology",
    "environment",
    "recovery",
}


def _payload() -> dict[str, object]:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def _write_payload(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "v1.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _scenario(payload: dict[str, object], scenario_id: str) -> dict[str, object]:
    scenarios = payload["scenarios"]
    assert isinstance(scenarios, list)
    for row in scenarios:
        assert isinstance(row, dict)
        if row["id"] == scenario_id:
            return row
    raise AssertionError(f"missing scenario fixture: {scenario_id}")


def test_loads_complete_generic_v1_corpus_from_only_public_contract_data() -> None:
    corpus = load_scenario_corpus(CORPUS_PATH)

    assert corpus.version == "desktop-e2e/v1"
    assert {scenario.scenario_id for scenario in corpus.scenarios} >= _REQUIRED_SCENARIOS
    assert {scenario.coverage_group for scenario in corpus.scenarios} >= _REQUIRED_COVERAGE_GROUPS
    assert {scenario.transport for scenario in corpus.scenarios} == {
        "streamable_http",
        "sse",
    }
    assert all(scenario.tool_name for scenario in corpus.scenarios)
    assert all(scenario.required_capabilities for scenario in corpus.scenarios)
    assert all(scenario.fixture_reset == "required" for scenario in corpus.scenarios)
    assert all(scenario.fixture_observation for scenario in corpus.scenarios)
    assert all(scenario.cleanup_assertion == "zero_state" for scenario in corpus.scenarios)
    assert all(scenario.normalization_profile for scenario in corpus.scenarios)

    taxonomy_pairs = {
        (rule.status, rule.reason) for rule in TERMINAL_OUTCOME_TAXONOMY_V1
    }
    assert all(
        pair in taxonomy_pairs
        for scenario in corpus.scenarios
        for pair in scenario.terminal_outcomes
    )
    assert corpus.validate_resolved_outcome(
        "state-locked",
        (TerminalStatusV1.BLOCKED, TerminalReasonV1.DESKTOP_LOCKED),
    ) == (TerminalStatusV1.BLOCKED, TerminalReasonV1.DESKTOP_LOCKED)

    rendered = CORPUS_PATH.read_text(encoding="utf-8").casefold()
    for private_value in (
        "legacy_url",
        "legacy_token",
        "endpoint",
        "127.0.0.1",
        "localhost",
        "clipboard_content",
        "window_text",
        "screenshot",
        "image_hash",
        "path",
        "process_id",
        "session_id",
    ):
        assert private_value not in rendered


@pytest.mark.parametrize(
    ("mutator", "error"),
    [
        (
            lambda payload: payload["scenarios"].append(  # type: ignore[index, union-attr]
                dict(_scenario(payload, "input-click"))
            ),
            "scenario_duplicate_id",
        ),
        (
            lambda payload: _scenario(payload, "input-click")["tool"].update(  # type: ignore[index, union-attr]
                {"name": "not-a-public-tool"}
            ),
            "scenario_tool_name",
        ),
        (
            lambda payload: _scenario(payload, "input-click")["tool"].update(  # type: ignore[index, union-attr]
                {"arguments": {"target": "fixture_primary"}}
            ),
            "scenario_tool_schema",
        ),
        (
            lambda payload: _scenario(payload, "input-unicode-bmp")["tool"].update(  # type: ignore[index, union-attr]
                {"arguments": {}}
            ),
            "scenario_tool_schema",
        ),
        (
            lambda payload: _scenario(payload, "input-click")["tool"].update(  # type: ignore[index, union-attr]
                {"arguments": {"x": "available", "y": "available"}}
            ),
            "scenario_tool_schema",
        ),
        (
            lambda payload: _scenario(payload, "input-click")["tool"].update(  # type: ignore[index, union-attr]
                {"arguments": {"x": 96, "y": 96, "button": 1}}
            ),
            "scenario_tool_schema",
        ),
        (
            lambda payload: _scenario(payload, "uia-snapshot").update(  # type: ignore[union-attr]
                {"coverage_group": "input"}
            ),
            "scenario_coverage_missing",
        ),
        (
            lambda payload: _scenario(payload, "input-click")["tool"].update(  # type: ignore[index, union-attr]
                {"legacy_url": "private"}
            ),
            "scenario_tool_keys",
        ),
        (
            lambda payload: _scenario(payload, "state-normal").update(  # type: ignore[union-attr]
                {"status": "pass"}
            ),
            "scenario_keys",
        ),
        (
            lambda payload: _scenario(payload, "state-normal").update(  # type: ignore[union-attr]
                {"terminal_outcomes": [{"status": "pass", "reason": "freeform"}]}
            ),
            "scenario_terminal_status",
        ),
        (
            lambda payload: _scenario(payload, "state-normal").update(  # type: ignore[union-attr]
                {
                    "terminal_outcomes": [
                        {
                            "status": "passed",
                            "reason": "desktop_locked",
                        }
                    ]
                }
            ),
            "scenario_terminal_pair",
        ),
        (
            lambda payload: _scenario(payload, "state-normal").update(  # type: ignore[union-attr]
                {
                    "terminal_outcomes": [
                        {
                            "status": "failed",
                            "reason": "product_behavior_failed",
                        }
                    ]
                }
            ),
            "scenario_terminal_facts",
        ),
    ],
)
def test_corpus_rejects_unsafe_or_undeclared_rows_before_host_use(
    tmp_path: Path, mutator: object, error: str
) -> None:
    payload = _payload()
    assert callable(mutator)
    mutator(payload)

    with pytest.raises(ValueError, match=error):
        load_scenario_corpus(_write_payload(tmp_path, payload))


def test_corpus_requires_a_gated_topology_row_and_never_treats_absence_as_coverage(
    tmp_path: Path,
) -> None:
    payload = _payload()
    scenarios = payload["scenarios"]
    assert isinstance(scenarios, list)
    payload["scenarios"] = [
        row for row in scenarios if row["id"] != "topology-change-unavailable"
    ]

    with pytest.raises(ValueError, match="scenario_coverage_missing"):
        load_scenario_corpus(_write_payload(tmp_path, payload))


def test_non_image_profile_allows_null_tolerance_but_image_transform_requires_it(
    tmp_path: Path,
) -> None:
    payload = _payload()
    row = _scenario(payload, "input-click")
    profile = row["normalization_profile"]
    assert isinstance(profile, dict)
    allowed = profile["allowed_fields"]
    assert isinstance(allowed, dict)
    allowed.pop("image_result")
    profile["image_tolerance"] = None

    corpus = load_scenario_corpus(_write_payload(tmp_path, payload))
    scenario = next(item for item in corpus.scenarios if item.scenario_id == "input-click")
    observation = _normal_observation()
    observation.pop("image_result")
    assert "image_width" not in normalize_observation(scenario, observation)

    invalid = _payload()
    invalid_profile = _scenario(invalid, "input-click")["normalization_profile"]
    assert isinstance(invalid_profile, dict)
    invalid_profile["image_tolerance"] = None
    with pytest.raises(ValueError, match="scenario_image_tolerance_required"):
        load_scenario_corpus(_write_payload(tmp_path, invalid))


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (
            lambda profile: profile.update({"unordered_fields": []}),
            "scenario_normalization_unordered_field",
        ),
        (
            lambda profile: profile["allowed_fields"].update(  # type: ignore[index]
                {"fixture_state": "image_metadata"}
            ),
            "scenario_image_tolerance_field",
        ),
    ],
)
def test_corpus_rejects_incoherent_normalization_profiles(
    tmp_path: Path, mutate: object, error: str
) -> None:
    payload = _payload()
    profile = _scenario(payload, "input-click")["normalization_profile"]
    assert isinstance(profile, dict)
    assert callable(mutate)
    mutate(profile)

    with pytest.raises(ValueError, match=error):
        load_scenario_corpus(_write_payload(tmp_path, payload))


def _normal_observation() -> dict[str, object]:
    return {
        "terminal_status": "passed",
        "terminal_reason": "normal_delivery_verified",
        "delivery": "verified",
        "fixture_state": "matched",
        "time_bucket": "2026-07-20T10:23:45Z",
        "handle_category": 1234,
        "process_category": 4321,
        "session_category": "session-opaque",
        "transport_category": "connection-opaque",
        "capabilities": ["bounded", "available"],
        "image_result": {
            "width": 640,
            "height": 480,
            "mask_id": "fixture_region",
            "metric": "mean_absolute_error",
            "tolerance_class": "exact",
            "matched": True,
        },
    }


def test_normalization_is_allowlisted_deterministic_and_drops_volatile_values() -> None:
    scenario = load_scenario_corpus(CORPUS_PATH).scenarios[0]
    normalized = normalize_observation(scenario, _normal_observation())

    assert list(normalized) == sorted(normalized)
    assert normalized["time_bucket"] == "time_bucket"
    assert normalized["handle_category"] == "opaque_handle"
    assert normalized["process_category"] == "opaque_process"
    assert normalized["session_category"] == "opaque_session"
    assert normalized["transport_category"] == "opaque_transport"
    assert normalized["capabilities"] == ("available", "bounded")
    assert normalized["image_width"] == 640
    assert normalized["image_height"] == 480
    assert normalized["image_mask"] == "fixture_region"
    assert normalized["image_metric"] == "mean_absolute_error"
    assert normalized["image_tolerance_class"] == "exact"
    assert normalized["image_matched"] is True
    rendered = repr(normalized)
    for secret in ("1234", "4321", "session-opaque", "connection-opaque", "2026-07-20"):
        assert secret not in rendered


@pytest.mark.parametrize(
    "mutator",
    [
        lambda observation: observation.update({"window_text": "private"}),
        lambda observation: observation.update({"capabilities": ["available", "unknown"]}),
        lambda observation: observation["image_result"].update({"pixels": "private"}),
        lambda observation: observation["image_result"].update({"metric": "hash"}),
        lambda observation: observation["image_result"].update({"matched": "yes"}),
        lambda observation: observation.update({"terminal_reason": "desktop_locked"}),
    ],
)
def test_normalization_rejects_undeclared_or_unsafe_values(mutator: object) -> None:
    scenario = load_scenario_corpus(CORPUS_PATH).scenarios[0]
    observation = _normal_observation()
    assert callable(mutator)
    mutator(observation)

    with pytest.raises(ValueError):
        normalize_observation(scenario, observation)


def test_differences_are_sorted_safe_and_keep_terminal_semantics() -> None:
    scenario = load_scenario_corpus(CORPUS_PATH).scenarios[0]
    public = normalize_observation(scenario, _normal_observation())
    legacy_input = _normal_observation()
    legacy_input["fixture_state"] = "mismatch"
    legacy = normalize_observation(scenario, legacy_input)
    differences = diff_normalized_observations(scenario, public, legacy)

    assert [(item.scenario_id, item.category, item.field) for item in differences] == sorted(
        (item.scenario_id, item.category, item.field) for item in differences
    )
    assert [item.field for item in differences] == ["fixture_state"]
    assert differences[0].public == "matched"
    assert differences[0].legacy == "mismatch"


def test_corpus_allows_schema_failure_as_alternate_to_valid_success(tmp_path: Path) -> None:
    payload = _payload()
    row = _scenario(payload, "state-normal")
    row["terminal_outcomes"].append({"status": "failed", "reason": "schema_contract_invalid"})
    path = tmp_path / "scenarios.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_scenario_corpus(path)
    assert loaded.validate_resolved_outcome("state-normal", (TerminalStatusV1.FAILED, TerminalReasonV1.SCHEMA_CONTRACT_INVALID))
