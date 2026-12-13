from __future__ import annotations

import pytest

from winact_mcp.backends.base import (
    AvailabilityState,
    BackendDisabledError,
    BackendStatus,
    BackendUnavailableError,
    UnsupportedPlatformError,
    module_available,
)


@pytest.mark.parametrize(
    ("state", "error_type"),
    [
        (AvailabilityState.DISABLED, BackendDisabledError),
        (AvailabilityState.UNAVAILABLE, BackendUnavailableError),
        (AvailabilityState.UNSUPPORTED_PLATFORM, UnsupportedPlatformError),
    ],
)
def test_status_raises_precise_typed_error(
    state: AvailabilityState, error_type: type[Exception]
) -> None:
    status = BackendStatus("example", state, "expected reason", ("safe",))
    with pytest.raises(error_type, match="expected reason"):
        status.require_available()
    assert status.as_dict() == {
        "name": "example",
        "state": state.value,
        "available": False,
        "reason": "expected reason",
        "capabilities": ["safe"],
    }


def test_available_status_does_not_raise() -> None:
    status = BackendStatus("example", AvailabilityState.AVAILABLE, "ready", ("safe",))
    status.require_available()
    assert status.available is True


def test_module_probe_never_imports_and_handles_finder_errors() -> None:
    calls: list[str] = []

    def finder(name: str) -> None:
        calls.append(name)
        raise ModuleNotFoundError(name)

    assert module_available("optional_gui", finder=finder) is False
    assert calls == ["optional_gui"]
