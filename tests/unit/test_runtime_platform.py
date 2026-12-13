from __future__ import annotations

from winact_mcp.backends import AvailabilityState
from winact_mcp.runtime import windows_runtime_status


def test_runtime_platform_status_is_concise_and_import_safe() -> None:
    unsupported = windows_runtime_status("Darwin")
    assert unsupported.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert unsupported.reason == (
        "Windows GUI runtime is unsupported on Darwin; "
        "pure package features remain available"
    )
    assert windows_runtime_status("Windows").available is True
