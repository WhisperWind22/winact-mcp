"""Portable schema contracts for the Phase 3 Windows evidence command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.desktop_e2e.models import (
    CleanupAudit,
    DesktopE2EReport,
    HostPreflight,
    ScenarioObservation,
    TerminalReasonV1,
    TerminalStatusV1,
    validate_report,
)
from verify_phase3_windows_smoke import (
    ARTIFACT_VERSION,
    FIXTURE_VERSION,
    REQUIRED_SCENARIOS,
    execute_smoke,
    validate_artifact,
)


def _response(scenario: str) -> dict[str, Any]:
    receipts = {
        "drag_left_60hz": ("COMPLETED", 4, 4),
        "unicode_bmp_utf16": ("COMPLETED", 2, 2),
        "unicode_supplementary_utf16": ("COMPLETED", 4, 4),
        "partial_delivery": ("INPUT_PARTIAL", 4, 2),
        "zero_delivery_target_higher": ("UIPI_DENIED", 2, 0),
        "cleanup_after_partial": ("INPUT_PARTIAL", 3, 2),
    }
    status, requested, inserted = receipts[scenario]
    integrity: dict[str, str] = {"verdict": "not_applicable"}
    if scenario == "zero_delivery_target_higher":
        integrity = {
            "injector_band": "medium",
            "target_band": "high",
            "verdict": "target_higher_proven",
        }
    cleanup = {
        "owner_scope": "action",
        "status": "ok",
        "attempted_count": 0,
        "released_count": 0,
        "remaining_count": 0,
    }
    if scenario == "cleanup_after_partial":
        cleanup.update(attempted_count=1, released_count=1)
    cadence: dict[str, int] = {}
    if scenario == "drag_left_60hz":
        cadence = {"hz": 60, "resolved_steps": 1}
    return {
        "version": FIXTURE_VERSION,
        "scenario": scenario,
        "receipt": {
            "status": status,
            "requested_count": requested,
            "inserted_count": inserted,
        },
        "integrity": integrity,
        "cadence": cadence,
        "cleanup": cleanup,
    }


def test_runner_rejects_simulated_fixture_as_blocked_evidence(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "phase3.json"
    requests: list[tuple[str, dict[str, object] | None]] = []

    def request(url: str, payload: dict[str, object] | None) -> dict[str, Any]:
        requests.append((url, payload))
        if url.endswith("/health"):
            return {
                "version": FIXTURE_VERSION,
                "ready": True,
                "server_transport": "http://127.0.0.1:9876/mcp",
                "delivery_mode": "simulated",
            }
        assert payload == {
            "version": FIXTURE_VERSION,
            "token": "opaque-fixture-token",
            "scenario": REQUIRED_SCENARIOS[len(requests) - 2],
        }
        return _response(str(payload["scenario"]))

    assert (
        execute_smoke(
            endpoint="http://127.0.0.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name="Windows",
            interactive_session=lambda: True,
            request_json=request,
        )
        == 1
    )
    artifact = json.loads(evidence.read_text(encoding="utf-8"))
    validate_artifact(artifact)
    assert artifact["version"] == ARTIFACT_VERSION
    assert artifact["status"] == "blocked"
    assert artifact["reason"] == "real_desktop_evidence_unavailable"
    assert artifact["scenarios"] == []
    rendered = json.dumps(artifact).casefold()
    for forbidden in ("opaque-fixture-token", "127.0.0.1", "text", "clipboard"):
        assert forbidden not in rendered


def test_runner_rejects_claimed_real_mode_without_endpoint_desktop_proof(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "phase3.json"
    requests: list[str] = []

    def request(url: str, _payload: dict[str, object] | None) -> dict[str, Any]:
        requests.append(url)
        return {
            "version": FIXTURE_VERSION,
            "ready": True,
            "server_transport": "http://127.0.0.1:9876/mcp",
            "delivery_mode": "real_windows_desktop",
        }

    assert (
        execute_smoke(
            endpoint="http://127.0.0.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name="Windows",
            interactive_session=lambda: True,
            request_json=request,
        )
        == 1
    )
    artifact = json.loads(evidence.read_text(encoding="utf-8"))
    assert artifact["status"] == "blocked"
    assert artifact["reason"] == "real_desktop_evidence_unavailable"
    assert requests == ["http://127.0.0.1:9875/phase3-fixture/v1/health"]


def test_runner_pass_requires_proof_from_the_declared_mcp_endpoint(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "phase3.json"
    probed: list[str] = []

    def request(url: str, payload: dict[str, object] | None) -> dict[str, Any]:
        if url.endswith("/health"):
            return {
                "version": FIXTURE_VERSION,
                "ready": True,
                "server_transport": "http://127.0.0.1:9876/mcp",
                "delivery_mode": "real_windows_desktop",
            }
        assert payload is not None
        return _response(str(payload["scenario"]))

    def probe(endpoint: str) -> dict[str, Any]:
        probed.append(endpoint)
        return {
            "endpoint": endpoint,
            "production_status": "COMPLETED",
            "desktop_delivery": True,
            "disposable_target": True,
        }

    assert (
        execute_smoke(
            endpoint="http://127.0.0.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name="Windows",
            interactive_session=lambda: True,
            request_json=request,
            real_desktop_probe=probe,
        )
        == 0
    )
    assert probed == ["http://127.0.0.1:9876/mcp"]
    assert json.loads(evidence.read_text(encoding="utf-8"))["status"] == "passed"


@pytest.mark.parametrize(
    ("platform_name", "interactive", "expected_reason"),
    [
        ("Linux", lambda: True, "unsupported_platform"),
        ("Windows", lambda: False, "interactive_session_unavailable"),
    ],
)
def test_runner_writes_schema_valid_blocked_artifact_for_host_preflight(
    tmp_path: Path,
    platform_name: str,
    interactive: Any,
    expected_reason: str,
) -> None:
    evidence = tmp_path / "blocked.json"
    assert (
        execute_smoke(
            endpoint="http://127.0.0.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name=platform_name,
            interactive_session=interactive,
            request_json=lambda *_: pytest.fail("request must not be made"),
        )
        == 1
    )
    artifact = json.loads(evidence.read_text(encoding="utf-8"))
    validate_artifact(artifact)
    assert artifact == {
        "version": ARTIFACT_VERSION,
        "phase": "03",
        "status": "blocked",
        "reason": expected_reason,
        "scenarios": [],
    }


@pytest.mark.parametrize(
    "mutate",
    [
        lambda response: response.update(extra=True),
        lambda response: response.update(version="wrong"),
        lambda response: response["receipt"].update(inserted_count=1),
        lambda response: response["integrity"].update(text="secret"),
        lambda response: response.pop("cleanup"),
    ],
)
def test_runner_rejects_untrusted_fixture_responses_as_blocked(
    tmp_path: Path, mutate: Any
) -> None:
    evidence = tmp_path / "blocked.json"

    def request(url: str, payload: dict[str, object] | None) -> dict[str, Any]:
        if url.endswith("/health"):
            return {
                "version": FIXTURE_VERSION,
                "ready": True,
                "server_transport": "http://127.0.0.1:9876/mcp",
                "delivery_mode": "real_windows_desktop",
            }
        response = _response(str(payload["scenario"]))
        if payload["scenario"] == "drag_left_60hz":
            mutate(response)
        return response

    assert (
        execute_smoke(
            endpoint="http://127.0.0.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name="Windows",
            interactive_session=lambda: True,
            request_json=request,
            real_desktop_probe=lambda endpoint: {
                "endpoint": endpoint,
                "production_status": "COMPLETED",
                "desktop_delivery": True,
                "disposable_target": True,
            },
        )
        == 1
    )
    artifact = json.loads(evidence.read_text(encoding="utf-8"))
    validate_artifact(artifact)
    assert artifact["status"] == "blocked"
    assert artifact["scenarios"] == []


def test_runner_rejects_non_loopback_urls_without_network_access(tmp_path: Path) -> None:
    evidence = tmp_path / "blocked.json"
    assert (
        execute_smoke(
            endpoint="http://192.0.2.1:9876/mcp",
            fixture="http://127.0.0.1:9875",
            fixture_token="opaque-fixture-token",
            evidence=evidence,
            platform_name="Windows",
            interactive_session=lambda: True,
            request_json=lambda *_: pytest.fail("request must not be made"),
        )
        == 1
    )
    assert json.loads(evidence.read_text(encoding="utf-8"))["reason"] == "fixture_unavailable"


def test_validator_rejects_passing_artifact_without_complete_cleanup_proof() -> None:
    with pytest.raises(ValueError):
        validate_artifact(
            {
                "version": ARTIFACT_VERSION,
                "phase": "03",
                "status": "passed",
                "reason": None,
                "scenarios": [],
            }
        )


def test_simulated_phase3_success_cannot_upgrade_to_phase5_desktop_pass() -> None:
    """A self-attested Phase 3 fixture never supplies Phase 5 proof inputs."""
    report = DesktopE2EReport(
        version="desktop-e2e/v1",
        wheel_version="installed",
        transport="streamable_http",
        profile="normal",
        status=TerminalStatusV1.FAILED,
        reason=TerminalReasonV1.TERMINAL_TAXONOMY_NO_MATCH,
        preflight=HostPreflight(
            platform="windows",
            interactive_session="available",
            input_desktop="available",
            fixture="available",
            public_server="available",
            legacy_oracle="available",
            rdp_delivery="not_rdp",
            integrity_relation="non_restricted",
            declared_capability="available",
            observed_profile="normal",
            facts_consistency="consistent",
        ),
        observations=(
            ScenarioObservation(
                delivery="started",
                schema_contract="valid",
                fixture_observation="not_applicable",
                product_behavior="not_applicable",
                comparison="not_applicable",
            ),
        ),
        normalized_observations=(),
        differences=(),
        cleanup=CleanupAudit(
            held_keys=0,
            held_buttons=0,
            active_leases=0,
            sidecar_live=False,
            sidecar_quarantined=False,
            fixture_reset="completed",
        ),
    )

    validate_report(report)
    assert report.status is not TerminalStatusV1.PASSED
