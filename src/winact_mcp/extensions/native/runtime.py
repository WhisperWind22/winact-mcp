"""Import-safe public runtime boundary for the optional native extension."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any

from winact_mcp.backends.base import AvailabilityState, BackendStatus

NATIVE_EXTENSION_NAME = "native"
NATIVE_BEHAVIOR_NAMES = ("screenshot", "capture_diagnostics", "record_region")
_NATIVE_CAPABILITY_ALLOWLIST = frozenset(
    {"desktop", "window", "wgc", "dxgi", "stdio-json"}
)
NATIVE_COMPATIBILITY_METADATA = {
    "extension": NATIVE_EXTENSION_NAME,
    "adds_mcp_tool_names": False,
    "mcp_tool_names": [],
    "behavior_backend_gate_for": list(NATIVE_BEHAVIOR_NAMES),
    "compatibility_note": (
        "Native is an optional backend/behavior gate for existing capture tools; "
        "it does not add standalone legacy MCP tool names."
    ),
}


@dataclass(frozen=True, slots=True)
class NativeExtensionConfig:
    """Explicit native runtime config wrapper.

    The wrapper deliberately accepts only the generic keys already understood by
    ``NativeSidecarConfig``: ``enabled``, ``executable``, ``probe_timeout``, and
    ``startup_timeout``.  It does not introduce local defaults or private keys.
    """

    sidecar: Any

    @classmethod
    def disabled(cls) -> NativeExtensionConfig:
        """Return the disabled default without reading environment variables."""
        from .sidecar import NativeSidecarConfig

        return cls(sidecar=NativeSidecarConfig())

    @classmethod
    def from_mapping(
        cls, values: Mapping[str, Any] | None
    ) -> NativeExtensionConfig:
        """Build from operator-supplied generic native sidecar mapping keys."""
        from .sidecar import NativeSidecarConfig

        return cls(sidecar=NativeSidecarConfig.from_mapping(values))

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None
    ) -> NativeExtensionConfig:
        """Build from documented generic native sidecar environment keys only."""
        from .sidecar import NativeSidecarConfig

        return cls(sidecar=NativeSidecarConfig.from_env(environ))


@dataclass(frozen=True, slots=True)
class NativeRuntimeStatus:
    """Public, sanitized native extension runtime status."""

    name: str
    state: AvailabilityState
    reason: str
    capabilities: tuple[str, ...] = ()
    behavior_names: tuple[str, ...] = NATIVE_BEHAVIOR_NAMES
    compatibility: Mapping[str, Any] = field(
        default_factory=lambda: dict(NATIVE_COMPATIBILITY_METADATA)
    )
    attached_backend: bool = False
    error_type: str | None = None

    @property
    def enabled(self) -> bool:
        """Return whether the optional runtime was explicitly enabled."""
        return self.state is not AvailabilityState.DISABLED

    @property
    def available(self) -> bool:
        """Return whether the native runtime can be attached now."""
        return self.state is AvailabilityState.AVAILABLE

    @property
    def supported(self) -> bool:
        """Return whether the current platform supports this native runtime."""
        return self.state is not AvailabilityState.UNSUPPORTED_PLATFORM

    def as_dict(self) -> dict[str, Any]:
        """Return JSON-compatible status with no private path or secret fields."""
        data: dict[str, Any] = {
            "name": self.name,
            "state": self.state.value,
            "enabled": self.enabled,
            "supported": self.supported,
            "available": self.available,
            "reason": self.reason,
            "capabilities": list(self.capabilities),
            "behavior_names": list(self.behavior_names),
            "compatibility": dict(self.compatibility),
            "attached_backend": self.attached_backend,
        }
        if self.error_type:
            data["error_type"] = self.error_type
        return data


def native_compatibility_metadata() -> dict[str, Any]:
    """Return public compatibility metadata for registry/server surfaces."""
    return dict(NATIVE_COMPATIBILITY_METADATA)


def _coerce_config(config: Any = None) -> NativeExtensionConfig:
    if isinstance(config, NativeExtensionConfig):
        return config
    if config is None:
        return NativeExtensionConfig.disabled()
    # Existing G004 callers pass NativeSidecarConfig directly; preserve that.
    return NativeExtensionConfig(sidecar=config)


def _status_from_backend_status(
    status: BackendStatus, *, attached_backend: bool = False
) -> NativeRuntimeStatus:
    return NativeRuntimeStatus(
        name=NATIVE_EXTENSION_NAME,
        state=status.state,
        reason=status.reason,
        capabilities=tuple(
            capability
            for capability in status.capabilities
            if capability in _NATIVE_CAPABILITY_ALLOWLIST
        ),
        attached_backend=attached_backend,
    )


def native_runtime_status(
    config: NativeExtensionConfig | Any | None = None,
    *,
    platform_name: str | None = None,
    probe: Callable[..., BackendStatus] | None = None,
) -> NativeRuntimeStatus:
    """Probe native runtime status without mutating any tool context.

    The default path performs the bounded G004 sidecar probe only after explicit
    enablement.  Tests and higher-level runtimes may inject ``probe`` to avoid
    process execution entirely.
    """
    runtime_config = _coerce_config(config)
    if getattr(runtime_config.sidecar, "enabled", False) is False:
        return NativeRuntimeStatus(
            name=NATIVE_EXTENSION_NAME,
            state=AvailabilityState.DISABLED,
            reason="native sidecar is disabled",
        )
    if probe is None:
        from .sidecar import probe_sidecar

        probe = probe_sidecar
    try:
        status = probe(runtime_config.sidecar, platform_name=platform_name)
    except Exception as exc:
        return NativeRuntimeStatus(
            name=NATIVE_EXTENSION_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason=f"native runtime probe failed ({type(exc).__name__})",
            error_type=type(exc).__name__,
        )
    return _status_from_backend_status(status)


def _context_backends(context: Any) -> MutableMapping[str, Any]:
    backends = getattr(context, "backends", None)
    if isinstance(backends, MutableMapping):
        return backends
    raise TypeError("context must expose a mutable 'backends' mapping")


def build_native_capture_backend(
    config: NativeExtensionConfig | Any | None = None,
    *,
    platform_name: str | None = None,
    sidecar_factory: Callable[[Any], Any] | None = None,
) -> Any:
    """Create the native capture backend through an explicit factory call."""
    runtime_config = _coerce_config(config)
    if sidecar_factory is None:
        from winact_mcp.backends.capture import NativeCaptureBackend
        from .sidecar import NativeSidecarFactory

        client = NativeSidecarFactory(runtime_config.sidecar).create(
            platform_name=platform_name
        )
        return NativeCaptureBackend(client)
    return sidecar_factory(runtime_config.sidecar)


def attach_native_capture_backend(
    context: Any,
    config: NativeExtensionConfig | Any | None = None,
    *,
    platform_name: str | None = None,
    backend_key: str = "capture",
    probe: Callable[..., BackendStatus] | None = None,
    backend_factory: Callable[[NativeExtensionConfig], Any] | None = None,
) -> NativeRuntimeStatus:
    """Attach native capture backend to ``context`` only when available.

    Disabled, unsupported, or unavailable states are no-ops and never mutate the
    context.  Attachment errors are sanitized to exception type only, avoiding
    private operator paths or secrets in public status output.
    """
    runtime_config = _coerce_config(config)
    status = native_runtime_status(
        runtime_config, platform_name=platform_name, probe=probe
    )
    if not status.available:
        return status

    try:
        backend = (
            backend_factory(runtime_config)
            if backend_factory is not None
            else build_native_capture_backend(runtime_config, platform_name=platform_name)
        )
    except Exception as exc:
        return NativeRuntimeStatus(
            name=NATIVE_EXTENSION_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason=f"native capture backend attach failed ({type(exc).__name__})",
            capabilities=status.capabilities,
            error_type=type(exc).__name__,
        )

    _context_backends(context)[backend_key] = backend
    return NativeRuntimeStatus(
        name=NATIVE_EXTENSION_NAME,
        state=AvailabilityState.AVAILABLE,
        reason="native capture backend attached",
        capabilities=status.capabilities,
        attached_backend=True,
    )


__all__ = [
    "NATIVE_BEHAVIOR_NAMES",
    "NATIVE_COMPATIBILITY_METADATA",
    "NATIVE_EXTENSION_NAME",
    "NativeExtensionConfig",
    "NativeRuntimeStatus",
    "attach_native_capture_backend",
    "build_native_capture_backend",
    "native_compatibility_metadata",
    "native_runtime_status",
]
