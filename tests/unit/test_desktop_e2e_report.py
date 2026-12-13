"""Strict serialization and privacy contracts for Phase 5 reports."""

from __future__ import annotations

import copy
import json

import pytest

from tests.desktop_e2e.models import (
    CleanupAudit,
    DesktopE2EReport,
    DiffEntry,
    HostPreflight,
    NormalizedObservation,
    ScenarioObservation,
    TerminalReasonV1,
    TerminalStatusV1,
    canonical_report_json,
    validate_normalized_observation,
    validate_report,
)


def _preflight(**overrides: str) -> HostPreflight:
    values = {
        "platform": "not_windows",
        "interactive_session": "not_checked",
        "input_desktop": "not_checked",
        "fixture": "not_checked",
        "public_server": "not_checked",
        "legacy_oracle": "not_checked",
        "rdp_delivery": "not_checked",
        "integrity_relation": "not_checked",
        "declared_capability": "not_checked",
        "observed_profile": "normal",
        "facts_consistency": "consistent",
    }
    values.update(overrides)
    return HostPreflight(**values)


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


def _blocked_report(**overrides: object) -> DesktopE2EReport:
    values: dict[str, object] = {
        "version": "desktop-e2e/v1",
        "wheel_version": "installed",
        "transport": "streamable_http",
        "profile": "normal",
        "status": TerminalStatusV1.BLOCKED,
        "reason": TerminalReasonV1.UNSUPPORTED_PLATFORM,
        "preflight": _preflight(),
        "observations": (
            ScenarioObservation(
                delivery="not_started",
                schema_contract="not_applicable",
                fixture_observation="not_applicable",
                product_behavior="not_applicable",
                comparison="not_applicable",
            ),
        ),
        "normalized_observations": (),
        "differences": (),
        "cleanup": _cleanup(),
    }
    values.update(overrides)
    return DesktopE2EReport(**values)


def test_report_is_exact_key_deterministic_and_payload_free() -> None:
    report = _blocked_report()

    validate_report(report)
    rendered = canonical_report_json(report)
    parsed = json.loads(rendered)

    assert rendered == canonical_report_json(report)
    assert list(parsed) == sorted(parsed)
    assert set(parsed) == {
        "cleanup",
        "differences",
        "normalized_observations",
        "observations",
        "preflight",
        "profile",
        "reason",
        "status",
        "transport",
        "version",
        "wheel_version",
    }
    assert parsed["status"] == "blocked"
    assert parsed["reason"] == "unsupported_platform"


@pytest.mark.parametrize(
    ("location", "unsafe_key", "unsafe_value"),
    [
        ("top", "unexpected", "value"),
        ("preflight", "desktop_name", "private desktop"),
        ("observation", "window_text", "private window text"),
        ("observation", "clipboard", "private clipboard"),
        ("observation", "image_bytes", "AA=="),
        ("observation", "image_hash", "private-image-hash"),
        ("preflight", "path", "/private/home"),
        ("preflight", "hwnd", 12345),
        ("preflight", "pid", 12345),
        ("top", "token", "opaque-token"),
        ("top", "endpoint_url", "http://127.0.0.1:9999"),
        ("top", "exception_detail", "private exception message"),
    ],
)
def test_report_rejects_unknown_or_private_ingress_fields(
    location: str, unsafe_key: str, unsafe_value: object
) -> None:
    value = _blocked_report().to_dict()
    mutated = copy.deepcopy(value)
    if location == "top":
        mutated[unsafe_key] = unsafe_value
    elif location == "preflight":
        mutated["preflight"][unsafe_key] = unsafe_value
    else:
        mutated["observations"][0][unsafe_key] = unsafe_value

    with pytest.raises(ValueError):
        validate_report(mutated)


@pytest.mark.parametrize(
    "value",
    ["unbounded private text", b"raw bytes", {"unknown": "mapping"}, ["array"]],
)
def test_normalized_observations_reject_raw_or_unbounded_values(value: object) -> None:
    with pytest.raises(ValueError):
        validate_normalized_observation(
            NormalizedObservation("generic_click", "fixture_state", value)  # type: ignore[arg-type]
        )


def test_report_rejects_incomplete_cleanup_and_forged_terminal_pair() -> None:
    normal_preflight = _preflight(
        platform="windows",
        interactive_session="available",
        input_desktop="available",
        fixture="available",
        public_server="available",
        legacy_oracle="available",
        rdp_delivery="not_rdp",
        integrity_relation="non_restricted",
        declared_capability="available",
    )
    delivered = ScenarioObservation(
        delivery="verified",
        schema_contract="valid",
        fixture_observation="matches",
        product_behavior="passed",
        comparison="matches",
    )
    forged = _blocked_report(
        status=TerminalStatusV1.PASSED,
        reason=TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        preflight=normal_preflight,
        observations=(delivered,),
        cleanup=_cleanup(held_keys=1),
    )

    with pytest.raises(ValueError, match="report_terminal_outcome"):
        validate_report(forged)


def test_report_rejects_unsorted_or_unsafe_differences() -> None:
    report = _blocked_report(
        differences=(
            DiffEntry("z_case", "behavior", "fixture_state", "matched", "mismatch"),
            DiffEntry("a_case", "behavior", "fixture_state", "matched", "mismatch"),
        )
    )

    with pytest.raises(ValueError, match="report_differences_order"):
        validate_report(report)
