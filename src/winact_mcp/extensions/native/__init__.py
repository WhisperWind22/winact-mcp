"""Public native extension boundary with no import-time process startup."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_SIDECAR_EXPORTS = {
    "NativeSidecarClient",
    "NativeSidecarConfig",
    "NativeSidecarError",
    "NativeSidecarFactory",
    "NativeSidecarFrame",
    "NativeSidecarProtocolError",
    "NativeSidecarTimeout",
    "probe_sidecar",
    "resolve_sidecar_executable",
}
_RUNTIME_EXPORTS = {
    "NATIVE_BEHAVIOR_NAMES",
    "NATIVE_COMPATIBILITY_METADATA",
    "NATIVE_EXTENSION_NAME",
    "NativeExtensionConfig",
    "NativeRuntimeStatus",
    "attach_native_capture_backend",
    "build_native_capture_backend",
    "native_compatibility_metadata",
    "native_runtime_status",
}

__all__ = sorted(_SIDECAR_EXPORTS | _RUNTIME_EXPORTS)


def __getattr__(name: str) -> Any:
    """Load sidecar/runtime surfaces only when explicitly requested."""
    if name in _SIDECAR_EXPORTS:
        module = import_module(".sidecar", __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    if name in _RUNTIME_EXPORTS:
        module = import_module(".runtime", __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
