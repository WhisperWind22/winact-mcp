"""Truth-table coverage for the core-owned optional capability identity."""

from __future__ import annotations

import pytest

from winact_mcp.backends.capabilities import CapabilityReport


@pytest.mark.parametrize(
    ("values", "expected_code"),
    [
        ({"registered": "no"}, "CAPABILITY_UNREGISTERED"),
        (
            {"registered": "yes", "enabled": "no"},
            "CAPABILITY_DISABLED",
        ),
        (
            {"registered": "yes", "enabled": "yes", "installed": "no"},
            "CAPABILITY_NOT_INSTALLED",
        ),
        (
            {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "no",
            },
            "CAPABILITY_INCOMPATIBLE",
        ),
        (
            {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "yes",
            },
            "CAPABILITY_NOT_EXECUTED",
        ),
        (
            {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "yes",
                "executable": "yes",
            },
            "CAPABILITY_READY",
        ),
        (
            {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "yes",
                "executable": "no",
            },
            "CAPABILITY_EXECUTION_FAILED",
        ),
    ],
)
def test_capability_report_uses_first_failed_stage_and_not_checked_tail(
    values: dict[str, str], expected_code: str
) -> None:
    report = CapabilityReport(feature="capture", features=("desktop",), **values)

    projection = report.public_projection()
    assert tuple(projection) == (
        "registered",
        "enabled",
        "installed",
        "compatible",
        "executable",
        "code",
        "features",
    )
    assert projection["code"] == expected_code

    fields = ("registered", "enabled", "installed", "compatible", "executable")
    first_no = next((index for index, field in enumerate(fields) if projection[field] == "no"), None)
    if first_no is not None:
        assert all(projection[field] == "not_checked" for field in fields[first_no + 1 :])


def test_metadata_only_success_does_not_imply_execution() -> None:
    report = CapabilityReport(
        feature="capture",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        features=("desktop",),
    )

    assert report.executable == "not_checked"
    assert report.public_projection()["code"] == "CAPABILITY_NOT_EXECUTED"


def test_explicit_bounded_execution_is_the_only_way_to_update_execution_state() -> None:
    startup = CapabilityReport(
        feature="capture",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        features=("desktop",),
    )

    succeeded = startup.with_execution("yes")
    failed = succeeded.with_execution("no")

    assert succeeded.public_projection()["code"] == "CAPABILITY_READY"
    assert failed.public_projection()["code"] == "CAPABILITY_EXECUTION_FAILED"
    assert startup.executable == "not_checked"


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "feature": "private-sidecar",
            "registered": "yes",
            "enabled": "yes",
            "installed": "yes",
            "compatible": "yes",
        },
        {
            "feature": "capture",
            "registered": "yes",
            "enabled": "yes",
            "installed": "yes",
            "compatible": "yes",
            "features": ("private/path",),
        },
        {
            "feature": "capture",
            "registered": "yes",
            "enabled": "yes",
            "installed": "not_checked",
            "compatible": "yes",
            "executable": "yes",
        },
        {
            "feature": "capture",
            "registered": "maybe",
            "enabled": "yes",
            "installed": "yes",
            "compatible": "yes",
        },
    ],
)
def test_capability_report_rejects_unknown_or_unsupported_public_values(
    kwargs: dict[str, object]
) -> None:
    with pytest.raises(ValueError):
        CapabilityReport(**kwargs)
