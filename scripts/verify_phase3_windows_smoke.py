"""Write bounded Phase 3 Windows smoke evidence from the test-only fixture."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import ipaddress
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen


ARTIFACT_VERSION = "phase3-windows-smoke/v1"
FIXTURE_VERSION = "phase3-fixture/v1"
REQUIRED_SCENARIOS = (
    "drag_left_60hz",
    "unicode_bmp_utf16",
    "unicode_supplementary_utf16",
    "partial_delivery",
    "zero_delivery_target_higher",
    "cleanup_after_partial",
)
_BLOCKED_REASONS = frozenset(
    {
        "unsupported_platform",
        "interactive_session_unavailable",
        "fixture_unavailable",
        "fixture_protocol_invalid",
        "real_desktop_evidence_unavailable",
    }
)
_EXPECTED_RECEIPTS = {
    "drag_left_60hz": ("COMPLETED", 4, 4),
    "unicode_bmp_utf16": ("COMPLETED", 2, 2),
    "unicode_supplementary_utf16": ("COMPLETED", 4, 4),
    "partial_delivery": ("INPUT_PARTIAL", 4, 2),
    "zero_delivery_target_higher": ("UIPI_DENIED", 2, 0),
    "cleanup_after_partial": ("INPUT_PARTIAL", 3, 2),
}
_CLEANUP_KEYS = {
    "owner_scope",
    "status",
    "attempted_count",
    "released_count",
    "remaining_count",
}
_REAL_DESKTOP_PROOF_KEYS = {
    "endpoint",
    "production_status",
    "desktop_delivery",
    "disposable_target",
}


def _is_loopback_url(value: str) -> bool:
    parsed = urlparse(str(value))
    if parsed.scheme != "http" or parsed.port is None or not parsed.hostname:
        return False
    try:
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return parsed.hostname.casefold() == "localhost"


def _artifact(*, status: str, reason: str | None, scenarios: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "version": ARTIFACT_VERSION,
        "phase": "03",
        "status": status,
        "reason": reason,
        "scenarios": scenarios,
    }


def _write_artifact(path: Path, artifact: dict[str, Any]) -> None:
    validate_artifact(artifact)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _blocked(path: Path, reason: str) -> int:
    _write_artifact(path, _artifact(status="blocked", reason=reason, scenarios=[]))
    return 1


def _default_interactive_session() -> bool:
    """Use conservative process-visible evidence; do not probe Windows off-host."""
    if os.name != "nt":
        return False
    return bool(os.environ.get("SESSIONNAME"))


def _request_json(url: str, payload: dict[str, object] | None) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        url,
        data=body,
        method="GET" if payload is None else "POST",
        headers={"content-type": "application/json"} if body is not None else {},
    )
    with urlopen(request, timeout=10) as response:  # noqa: S310 - loopback is enforced
        decoded = json.loads(response.read().decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("fixture_response_not_object")
    return decoded


def _validate_health(value: Mapping[str, Any], endpoint: str) -> str:
    if set(value) != {"version", "ready", "server_transport", "delivery_mode"}:
        raise ValueError("fixture_health_keys")
    if value.get("version") != FIXTURE_VERSION or value.get("ready") is not True:
        raise ValueError("fixture_health_version")
    if value.get("server_transport") != endpoint:
        raise ValueError("fixture_transport_mismatch")
    delivery_mode = value.get("delivery_mode")
    if delivery_mode not in {"simulated", "real_windows_desktop"}:
        raise ValueError("fixture_delivery_mode")
    return str(delivery_mode)


def _validate_real_desktop_proof(value: Mapping[str, Any], endpoint: str) -> None:
    """Require bounded evidence tied to the exact production MCP endpoint."""
    if set(value) != _REAL_DESKTOP_PROOF_KEYS:
        raise ValueError("real_desktop_proof_keys")
    if value.get("endpoint") != endpoint:
        raise ValueError("real_desktop_proof_endpoint")
    if value.get("production_status") != "COMPLETED":
        raise ValueError("real_desktop_proof_result")
    if value.get("desktop_delivery") is not True:
        raise ValueError("real_desktop_proof_delivery")
    if value.get("disposable_target") is not True:
        raise ValueError("real_desktop_proof_target")


def _validate_cleanup(value: Any, *, scenario: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _CLEANUP_KEYS:
        raise ValueError("fixture_cleanup_schema")
    result = dict(value)
    if (
        result.get("owner_scope") != "action"
        or result.get("status") != "ok"
        or any(not isinstance(result.get(key), int) for key in _CLEANUP_KEYS - {"owner_scope", "status"})
    ):
        raise ValueError("fixture_cleanup_values")
    expected_attempted = 1 if scenario == "cleanup_after_partial" else 0
    if result != {
        "owner_scope": "action",
        "status": "ok",
        "attempted_count": expected_attempted,
        "released_count": expected_attempted,
        "remaining_count": 0,
    }:
        raise ValueError("fixture_cleanup_contract")
    return result


def _validate_fixture_response(value: Mapping[str, Any], scenario: str) -> dict[str, Any]:
    if set(value) != {"version", "scenario", "receipt", "integrity", "cadence", "cleanup"}:
        raise ValueError("fixture_response_keys")
    if value.get("version") != FIXTURE_VERSION or value.get("scenario") != scenario:
        raise ValueError("fixture_response_identity")
    receipt = value.get("receipt")
    if not isinstance(receipt, Mapping) or set(receipt) != {
        "status",
        "requested_count",
        "inserted_count",
    }:
        raise ValueError("fixture_receipt_schema")
    expected_status, expected_requested, expected_inserted = _EXPECTED_RECEIPTS[scenario]
    if dict(receipt) != {
        "status": expected_status,
        "requested_count": expected_requested,
        "inserted_count": expected_inserted,
    }:
        raise ValueError("fixture_receipt_contract")
    integrity = value.get("integrity")
    if not isinstance(integrity, Mapping):
        raise ValueError("fixture_integrity_schema")
    if scenario == "zero_delivery_target_higher":
        if dict(integrity) != {
            "injector_band": "medium",
            "target_band": "high",
            "verdict": "target_higher_proven",
        }:
            raise ValueError("fixture_uipi_contract")
    elif dict(integrity) != {"verdict": "not_applicable"}:
        raise ValueError("fixture_integrity_contract")
    cadence = value.get("cadence")
    if not isinstance(cadence, Mapping):
        raise ValueError("fixture_cadence_schema")
    expected_cadence = {"hz": 60, "resolved_steps": 1} if scenario == "drag_left_60hz" else {}
    if dict(cadence) != expected_cadence:
        raise ValueError("fixture_cadence_contract")
    cleanup = _validate_cleanup(value.get("cleanup"), scenario=scenario)
    return {
        "scenario": scenario,
        "status": "passed",
        "receipt": dict(receipt),
        "integrity": dict(integrity),
        "timing_bucket": "bounded",
        "cadence": dict(cadence),
        "cleanup": cleanup,
    }


def validate_artifact(artifact: Mapping[str, Any]) -> None:
    """Validate the strict, payload-free on-disk evidence format."""
    if set(artifact) != {"version", "phase", "status", "reason", "scenarios"}:
        raise ValueError("artifact_keys")
    if artifact.get("version") != ARTIFACT_VERSION or artifact.get("phase") != "03":
        raise ValueError("artifact_identity")
    status = artifact.get("status")
    scenarios = artifact.get("scenarios")
    if not isinstance(scenarios, list):
        raise ValueError("artifact_scenarios_type")
    if status == "blocked":
        if artifact.get("reason") not in _BLOCKED_REASONS or scenarios:
            raise ValueError("artifact_blocked_contract")
        return
    if status != "passed" or artifact.get("reason") is not None:
        raise ValueError("artifact_status")
    if [entry.get("scenario") for entry in scenarios if isinstance(entry, Mapping)] != list(REQUIRED_SCENARIOS):
        raise ValueError("artifact_scenario_coverage")
    if len(scenarios) != len(REQUIRED_SCENARIOS):
        raise ValueError("artifact_scenario_count")
    for entry, scenario in zip(scenarios, REQUIRED_SCENARIOS, strict=True):
        if not isinstance(entry, Mapping) or set(entry) != {
            "scenario",
            "status",
            "receipt",
            "integrity",
            "timing_bucket",
            "cadence",
            "cleanup",
        }:
            raise ValueError("artifact_scenario_keys")
        if entry.get("status") != "passed" or entry.get("timing_bucket") != "bounded":
            raise ValueError("artifact_scenario_status")
        fixture_shape = {
            "version": FIXTURE_VERSION,
            "scenario": entry.get("scenario"),
            "receipt": entry.get("receipt"),
            "integrity": entry.get("integrity"),
            "cadence": entry.get("cadence"),
            "cleanup": entry.get("cleanup"),
        }
        _validate_fixture_response(fixture_shape, scenario)


def execute_smoke(
    *,
    endpoint: str,
    fixture: str,
    fixture_token: str,
    evidence: Path,
    platform_name: str | None = None,
    interactive_session: Callable[[], bool] = _default_interactive_session,
    request_json: Callable[[str, dict[str, object] | None], dict[str, Any]] = _request_json,
    real_desktop_probe: Callable[[str], Mapping[str, Any]] | None = None,
) -> int:
    """Run the six fixed scenarios or persist a bounded blocked prerequisite."""
    if (platform_name or os.name).casefold() not in {"windows", "nt"}:
        return _blocked(evidence, "unsupported_platform")
    if not interactive_session():
        return _blocked(evidence, "interactive_session_unavailable")
    if not _is_loopback_url(endpoint) or not _is_loopback_url(fixture):
        return _blocked(evidence, "fixture_unavailable")
    try:
        delivery_mode = _validate_health(
            request_json(f"{fixture}/phase3-fixture/v1/health", None), endpoint
        )
        if delivery_mode != "real_windows_desktop" or real_desktop_probe is None:
            return _blocked(evidence, "real_desktop_evidence_unavailable")
        _validate_real_desktop_proof(real_desktop_probe(endpoint), endpoint)
        scenarios = [
            _validate_fixture_response(
                request_json(
                    f"{fixture}/phase3-fixture/v1/run",
                    {
                        "version": FIXTURE_VERSION,
                        "token": fixture_token,
                        "scenario": scenario,
                    },
                ),
                scenario,
            )
            for scenario in REQUIRED_SCENARIOS
        ]
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return _blocked(evidence, "fixture_protocol_invalid")
    _write_artifact(evidence, _artifact(status="passed", reason=None, scenarios=scenarios))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 3 Windows smoke evidence runner")
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--fixture-token", required=True)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args(argv)
    return execute_smoke(
        endpoint=args.endpoint,
        fixture=args.fixture,
        fixture_token=args.fixture_token,
        evidence=args.evidence,
    )


if __name__ == "__main__":  # pragma: no cover - command entry point
    raise SystemExit(main())
