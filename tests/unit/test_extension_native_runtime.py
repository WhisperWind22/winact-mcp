from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from winact_mcp.backends import AvailabilityState, BackendStatus
from winact_mcp.extensions.native.runtime import (
    NATIVE_BEHAVIOR_NAMES,
    NativeExtensionConfig,
    attach_native_capture_backend,
    native_compatibility_metadata,
    native_runtime_status,
)
from winact_mcp.tools.context import ToolContext


def _status(state: AvailabilityState, reason: str = "synthetic") -> BackendStatus:
    return BackendStatus(
        name="native",
        state=state,
        reason=reason,
        capabilities=("stdio-json", "wgc"),
    )


def test_native_package_import_does_not_load_sidecar_or_windows_runtime() -> None:
    script = """
import json, sys
import winact_mcp.extensions.native
print(json.dumps({
    'sidecar_loaded': 'winact_mcp.extensions.native.sidecar' in sys.modules,
    'runtime_loaded': 'winact_mcp.extensions.native.runtime' in sys.modules,
    'mmap_loaded': 'mmap' in sys.modules,
}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[2],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    payload = json.loads(completed.stdout)
    assert payload == {
        "sidecar_loaded": False,
        "runtime_loaded": False,
        "mmap_loaded": False,
    }


def test_disabled_default_is_noop_and_does_not_probe_or_mutate_context() -> None:
    context = ToolContext()
    before = dict(context.backends)

    def fail_probe(*args: Any, **kwargs: Any) -> BackendStatus:
        raise AssertionError("disabled no-op should not need injected probe")

    status = attach_native_capture_backend(
        context,
        NativeExtensionConfig.from_mapping({}),
        platform_name="Windows",
        probe=fail_probe,
        backend_factory=lambda config: object(),
    )
    # Disabled config short-circuits before probe/backend construction, and the
    # context must remain byte-for-byte unchanged.
    assert status.state is AvailabilityState.DISABLED
    assert status.available is False
    assert context.backends == before
    assert NativeExtensionConfig.from_mapping({}).sidecar.enabled is False
    assert NativeExtensionConfig.from_mapping({}).sidecar.executable is None


def test_unsupported_and_unavailable_statuses_are_typed_sanitized_noops() -> None:
    context = ToolContext()
    config = NativeExtensionConfig.from_mapping(
        {"enabled": True, "executable": "/private/operator/bin/winact-native.exe"}
    )
    unsupported = attach_native_capture_backend(
        context,
        config,
        platform_name="Darwin",
        probe=lambda *args, **kwargs: _status(
            AvailabilityState.UNSUPPORTED_PLATFORM,
            "native requires Windows; current platform is Darwin",
        ),
        backend_factory=lambda runtime_config: (_ for _ in ()).throw(
            AssertionError("must not build")
        ),
    )
    assert unsupported.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert unsupported.supported is False
    assert context.backends == {}

    unavailable = attach_native_capture_backend(
        context,
        config,
        platform_name="Windows",
        probe=lambda *args, **kwargs: _status(
            AvailabilityState.UNAVAILABLE,
            "native sidecar executable is unavailable",
        ),
        backend_factory=lambda runtime_config: (_ for _ in ()).throw(
            AssertionError("must not build")
        ),
    )
    public = json.dumps(unavailable.as_dict(), sort_keys=True)
    assert unavailable.state is AvailabilityState.UNAVAILABLE
    assert unavailable.available is False
    assert context.backends == {}
    assert "/private/operator" not in public
    assert "winact-native.exe" not in public


def test_available_status_attaches_explicit_fake_backend_without_processes() -> None:
    context = ToolContext()
    fake_backend = object()
    calls: list[str] = []

    def fake_factory(config: NativeExtensionConfig) -> object:
        calls.append(str(config.sidecar.enabled))
        return fake_backend

    status = attach_native_capture_backend(
        context,
        NativeExtensionConfig.from_mapping({"enabled": True}),
        platform_name="Windows",
        probe=lambda *args, **kwargs: _status(AvailabilityState.AVAILABLE),
        backend_factory=fake_factory,
    )
    assert status.state is AvailabilityState.AVAILABLE
    assert status.attached_backend is True
    assert context.backends["capture"] is fake_backend
    assert calls == ["True"]


def test_attach_failure_is_sanitized_and_does_not_mutate_context() -> None:
    context = ToolContext()

    def leaking_factory(config: NativeExtensionConfig) -> object:
        del config
        raise RuntimeError("/private/operator/bin/winact-native.exe failed")

    status = attach_native_capture_backend(
        context,
        NativeExtensionConfig.from_mapping({"enabled": True}),
        platform_name="Windows",
        probe=lambda *args, **kwargs: _status(AvailabilityState.AVAILABLE),
        backend_factory=leaking_factory,
    )
    payload = json.dumps(status.as_dict(), sort_keys=True)
    assert status.state is AvailabilityState.UNAVAILABLE
    assert status.error_type == "RuntimeError"
    assert context.backends == {}
    assert "/private/operator" not in payload
    assert "winact-native.exe failed" not in payload


def test_compatibility_metadata_declares_no_native_mcp_tool_names() -> None:
    metadata = native_compatibility_metadata()
    assert metadata["extension"] == "native"
    assert metadata["adds_mcp_tool_names"] is False
    assert metadata["mcp_tool_names"] == []
    assert tuple(metadata["behavior_backend_gate_for"]) == NATIVE_BEHAVIOR_NAMES
    assert NATIVE_BEHAVIOR_NAMES == (
        "screenshot",
        "capture_diagnostics",
        "record_region",
    )


def test_runtime_status_probe_exception_is_typed_and_sanitized() -> None:
    config = NativeExtensionConfig.from_mapping(
        {"enabled": True, "executable": "/private/operator/bin/winact-native.exe"}
    )

    def boom(*args: Any, **kwargs: Any) -> BackendStatus:
        del args, kwargs
        raise OSError("/private/operator/bin/winact-native.exe")

    status = native_runtime_status(config, platform_name="Windows", probe=boom)
    payload = json.dumps(status.as_dict(), sort_keys=True)
    assert status.state is AvailabilityState.UNAVAILABLE
    assert status.error_type == "OSError"
    assert "/private/operator" not in payload
    assert "winact-native.exe" not in payload


def test_runtime_status_filters_untrusted_sidecar_capability_diagnostics() -> None:
    status = native_runtime_status(
        NativeExtensionConfig.from_mapping({"enabled": True}),
        platform_name="Windows",
        probe=lambda *args, **kwargs: BackendStatus(
            name="native",
            state=AvailabilityState.AVAILABLE,
            reason="native sidecar is available",
            capabilities=("wgc", "/private/operator/bin", "stderr=secret"),
        ),
    )

    assert status.as_dict()["capabilities"] == ["wgc"]
