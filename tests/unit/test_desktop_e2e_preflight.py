"""Portable contracts for the Phase 5 desktop-E2E host preflight."""

from __future__ import annotations

import pytest

from tests.desktop_e2e.models import (
    HostPreflight,
    ScenarioObservation,
    TerminalReasonV1,
    TerminalStatusV1,
    TERMINAL_OUTCOME_TAXONOMY_V1,
    CleanupAudit,
    resolve_terminal_outcome,
    validate_preflight,
)


def _preflight(**overrides: str) -> HostPreflight:
    values = {
        "platform": "windows",
        "interactive_session": "available",
        "input_desktop": "available",
        "fixture": "available",
        "public_server": "available",
        "legacy_oracle": "available",
        "rdp_delivery": "not_rdp",
        "integrity_relation": "non_restricted",
        "declared_capability": "available",
        "observed_profile": "normal",
        "facts_consistency": "consistent",
    }
    values.update(overrides)
    return HostPreflight(**values)


def _observation(**overrides: str) -> ScenarioObservation:
    values = {
        "delivery": "verified",
        "schema_contract": "valid",
        "fixture_observation": "matches",
        "product_behavior": "passed",
        "comparison": "matches",
    }
    values.update(overrides)
    return ScenarioObservation(**values)


def _cleanup(**overrides: object) -> CleanupAudit:
    values: dict[str, object] = {
        "held_keys": 0,
        "held_buttons": 0,
        "active_leases": 0,
        "sidecar_live": False,
        "sidecar_quarantined": False,
        "fixture_reset": "completed",
    }
    values.update(overrides)
    return CleanupAudit(**values)


def _outcome(
    preflight: HostPreflight,
    *,
    profile: str = "normal",
    observation: ScenarioObservation | None = None,
    cleanup: CleanupAudit | None = None,
) -> tuple[TerminalStatusV1, TerminalReasonV1]:
    return resolve_terminal_outcome(
        preflight,
        observation or _observation(),
        cleanup or _cleanup(),
        requested_profile=profile,
    )


def test_terminal_taxonomy_is_the_exact_frozen_23_row_table() -> None:
    assert [row.precedence for row in TERMINAL_OUTCOME_TAXONOMY_V1] == list(range(1, 24))
    assert [row.status for row in TERMINAL_OUTCOME_TAXONOMY_V1] == [
        TerminalStatusV1.FAILED,
        TerminalStatusV1.FAILED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.UNAVAILABLE,
        TerminalStatusV1.BLOCKED,
        TerminalStatusV1.UNAVAILABLE,
        TerminalStatusV1.FAILED,
        TerminalStatusV1.FAILED,
        TerminalStatusV1.FAILED,
        TerminalStatusV1.FAILED,
        TerminalStatusV1.PASSED,
        TerminalStatusV1.PASSED,
        TerminalStatusV1.PASSED,
        TerminalStatusV1.FAILED,
    ]
    assert [row.reason for row in TERMINAL_OUTCOME_TAXONOMY_V1] == list(TerminalReasonV1)


@pytest.mark.parametrize(
    ("preflight", "profile", "observation", "cleanup", "expected"),
    [
        (
            _preflight(platform="unknown"),
            "normal",
            _observation(delivery="not_started", schema_contract="not_applicable", fixture_observation="not_applicable", product_behavior="not_applicable", comparison="not_applicable"),
            _cleanup(),
            (TerminalStatusV1.FAILED, TerminalReasonV1.OBSERVED_FACTS_UNKNOWN),
        ),
        (
            _preflight(facts_consistency="conflict"),
            "normal",
            _observation(),
            _cleanup(),
            (TerminalStatusV1.FAILED, TerminalReasonV1.OBSERVED_FACTS_CONFLICT),
        ),
        (
            _preflight(observed_profile="rdp", rdp_delivery="available"),
            "normal",
            _observation(),
            _cleanup(),
            (TerminalStatusV1.BLOCKED, TerminalReasonV1.HOST_PROFILE_MISMATCH),
        ),
        (
            _preflight(platform="not_windows", fixture="not_checked", public_server="not_checked", legacy_oracle="not_checked", integrity_relation="not_checked"),
            "normal",
            _observation(delivery="not_started", schema_contract="not_applicable", fixture_observation="not_applicable", product_behavior="not_applicable", comparison="not_applicable"),
            _cleanup(),
            (TerminalStatusV1.BLOCKED, TerminalReasonV1.UNSUPPORTED_PLATFORM),
        ),
        (_preflight(interactive_session="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.INTERACTIVE_SESSION_UNAVAILABLE)),
        (_preflight(input_desktop="locked"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.DESKTOP_LOCKED)),
        (_preflight(input_desktop="secure"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.SECURE_INPUT_DESKTOP)),
        (_preflight(input_desktop="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.INPUT_DESKTOP_UNAVAILABLE)),
        (_preflight(fixture="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.FIXTURE_UNAVAILABLE)),
        (_preflight(public_server="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.PUBLIC_SERVER_UNAVAILABLE)),
        (_preflight(legacy_oracle="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE)),
        (_preflight(observed_profile="rdp", rdp_delivery="unavailable"), "rdp", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.RDP_DELIVERY_UNAVAILABLE)),
        (_preflight(observed_profile="elevated", integrity_relation="target_higher"), "elevated", _observation(), _cleanup(), (TerminalStatusV1.UNAVAILABLE, TerminalReasonV1.UIPI_TARGET_HIGHER_INTEGRITY)),
        (_preflight(integrity_relation="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.BLOCKED, TerminalReasonV1.INTEGRITY_RELATION_UNAVAILABLE)),
        (_preflight(declared_capability="unavailable"), "normal", _observation(), _cleanup(), (TerminalStatusV1.UNAVAILABLE, TerminalReasonV1.DECLARED_CAPABILITY_UNAVAILABLE)),
        (_preflight(), "normal", _observation(schema_contract="invalid"), _cleanup(), (TerminalStatusV1.FAILED, TerminalReasonV1.SCHEMA_CONTRACT_INVALID)),
        (_preflight(), "normal", _observation(fixture_observation="mismatch"), _cleanup(), (TerminalStatusV1.FAILED, TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH)),
        (_preflight(), "normal", _observation(product_behavior="failed"), _cleanup(), (TerminalStatusV1.FAILED, TerminalReasonV1.PRODUCT_BEHAVIOR_FAILED)),
        (_preflight(), "normal", _observation(), _cleanup(held_keys=1), (TerminalStatusV1.FAILED, TerminalReasonV1.CLEANUP_INCOMPLETE)),
        (_preflight(), "normal", _observation(), _cleanup(), (TerminalStatusV1.PASSED, TerminalReasonV1.NORMAL_DELIVERY_VERIFIED)),
        (_preflight(observed_profile="rdp", rdp_delivery="available"), "rdp", _observation(), _cleanup(), (TerminalStatusV1.PASSED, TerminalReasonV1.RDP_DELIVERY_VERIFIED)),
        (_preflight(observed_profile="elevated"), "elevated", _observation(), _cleanup(), (TerminalStatusV1.PASSED, TerminalReasonV1.ELEVATED_DELIVERY_VERIFIED)),
        (
            _preflight(),
            "normal",
            _observation(delivery="not_started", schema_contract="not_applicable", fixture_observation="not_applicable", product_behavior="not_applicable", comparison="not_applicable"),
            _cleanup(),
            (TerminalStatusV1.FAILED, TerminalReasonV1.TERMINAL_TAXONOMY_NO_MATCH),
        ),
    ],
)
def test_resolver_selects_every_taxonomy_pair_from_sanitized_facts(
    preflight: HostPreflight,
    profile: str,
    observation: ScenarioObservation,
    cleanup: CleanupAudit,
    expected: tuple[TerminalStatusV1, TerminalReasonV1],
) -> None:
    assert _outcome(preflight, profile=profile, observation=observation, cleanup=cleanup) == expected


def test_preflight_rejects_raw_or_unlisted_facts() -> None:
    with pytest.raises(ValueError, match="preflight_platform"):
        validate_preflight(_preflight(platform="macOS/Home/Desktop"))


def test_simulated_or_unproved_fixture_cannot_become_desktop_pass() -> None:
    simulated = _observation(
        delivery="started",
        fixture_observation="not_applicable",
        product_behavior="not_applicable",
        comparison="not_applicable",
    )
    assert _outcome(_preflight(), observation=simulated) == (
        TerminalStatusV1.FAILED,
        TerminalReasonV1.TERMINAL_TAXONOMY_NO_MATCH,
    )
