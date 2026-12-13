"""Import-safe capture protocols and explicit lazy backend factories."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .base import (
    AvailabilityState,
    BackendStatus,
    BackendUnavailableError,
    ModuleFinder,
    is_windows,
    module_available,
    unsupported_windows_status,
)

DEFAULT_CAPTURE_BACKEND = "mss"
MAX_CAPTURE_WIDTH = 16_384
MAX_CAPTURE_HEIGHT = 16_384
MAX_CAPTURE_PIXELS = 16_000_000
CAPTURE_CAPABILITIES = {
    "mss": ("desktop", "monitor", "region", "rgb"),
    "native": ("desktop", "window", "wgc", "dxgi", "bgra"),
}


def _checked_capture_dimensions(width: Any, height: Any) -> tuple[int, int]:
    """Return bounded positive capture dimensions or raise ``ValueError``."""
    checked_width = int(width)
    checked_height = int(height)
    if checked_width <= 0 or checked_height <= 0:
        raise ValueError("capture width and height must be positive")
    if checked_width > MAX_CAPTURE_WIDTH or checked_height > MAX_CAPTURE_HEIGHT:
        raise ValueError("capture dimensions exceed maximum width or height")
    if checked_width * checked_height > MAX_CAPTURE_PIXELS:
        raise ValueError("capture dimensions exceed maximum pixel area")
    return checked_width, checked_height


@dataclass(frozen=True, slots=True)
class CaptureRegion:
    """Validated logical capture rectangle."""

    left: int
    top: int
    width: int
    height: int

    def __post_init__(self) -> None:
        _checked_capture_dimensions(self.width, self.height)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> CaptureRegion:
        """Build a region and reject zero/negative dimensions."""
        region = cls(
            left=int(value.get("left", 0)),
            top=int(value.get("top", 0)),
            width=int(value.get("width", 0)),
            height=int(value.get("height", 0)),
        )
        return region

    def as_monitor(self) -> dict[str, int]:
        """Return the monitor mapping expected by mss."""
        return {
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True, slots=True)
class CaptureFrame:
    """Raw frame returned by capture adapters without optional image libraries."""

    backend: str
    width: int
    height: int
    stride: int
    pixel_format: str
    data: bytes
    requested_backend: str = "unknown"
    selected_backend: str = "unknown"
    fallback_used: bool = False


def capture_frame_to_rgb_array(frame: Any) -> Any:
    """Decode a bounded packed capture frame into an HxWx3 uint8 array."""
    import numpy as np

    width, height = _checked_capture_dimensions(frame.width, frame.height)
    pixel_format = str(getattr(frame, "pixel_format", "RGB8")).upper()
    channels = 4 if pixel_format in {"BGRA8", "RGBA8"} else 3
    stride = int(getattr(frame, "stride", width * channels))
    row_bytes = width * channels
    if stride < row_bytes:
        raise ValueError("capture frame stride is smaller than one pixel row")
    data = np.frombuffer(bytes(getattr(frame, "data", b"")), dtype=np.uint8)
    if data.size != stride * height:
        raise ValueError("capture frame payload does not match stride and height")
    rows = data.reshape((height, stride))[:, :row_bytes]
    array = rows.reshape((height, width, channels))
    if pixel_format == "BGRA8":
        return array[:, :, [2, 1, 0]]
    if pixel_format in {"RGB8", "RGBA8"}:
        return array[:, :, :3]
    raise ValueError("unsupported capture frame pixel format")


class CaptureBackendUnavailableError(RuntimeError):
    """Public-safe unavailable outcome for a requested capture backend."""

    code = "capture_backend_unavailable"

    def __init__(self) -> None:
        super().__init__(self.code)


class CaptureBackendMismatchError(RuntimeError):
    """Reject a frame whose producing adapter differs from selection truth."""

    code = "capture_backend_mismatch"

    def __init__(self) -> None:
        super().__init__(self.code)


def _requested_backend_label(name: str | None) -> str:
    """Return an allowlisted caller-visible request label."""
    normalized = str(name or DEFAULT_CAPTURE_BACKEND).strip().casefold()
    return normalized if normalized in {"mss", "native", "wgc", "dxgi"} else "unknown"


def adapt_capture_frame(
    frame: CaptureFrame,
    *,
    requested_backend: str,
    selected_backend: str,
    fallback_used: bool,
) -> CaptureFrame:
    """Copy and validate one adapter frame before attaching selection provenance."""
    width, height = _checked_capture_dimensions(frame.width, frame.height)
    stride = int(frame.stride)
    if stride <= 0:
        raise ValueError("capture frame stride must be positive")
    data = bytes(frame.data)
    if len(data) != stride * height:
        raise ValueError("capture frame payload does not match stride and height")
    actual_backend = select_capture_backend(explicit=frame.backend)
    if actual_backend != selected_backend:
        raise CaptureBackendMismatchError()
    return CaptureFrame(
        backend=actual_backend,
        width=width,
        height=height,
        stride=stride,
        pixel_format=str(frame.pixel_format),
        data=data,
        requested_backend=_requested_backend_label(requested_backend),
        selected_backend=selected_backend,
        fallback_used=bool(fallback_used),
    )


@runtime_checkable
class CaptureBackend(Protocol):
    """Small capture surface suitable for later tool adapters."""

    name: str

    def capture(
        self,
        *,
        region: CaptureRegion | None = None,
        target: str | Mapping[str, Any] | None = None,
        monitor: int | None = None,
    ) -> CaptureFrame: ...

    def close(self) -> None: ...


class CaptureBackendSelector:
    """Select one configured or explicitly requested adapter without hidden fallback."""

    def __init__(
        self,
        *,
        configured_backend: str,
        create_backend: Callable[[str], CaptureBackend],
        fallback_backend: str | None = None,
        backends: Mapping[str, CaptureBackend] | None = None,
    ) -> None:
        self._configured_backend = configured_backend
        self._configured_selection = select_capture_backend(explicit=configured_backend)
        self._fallback_backend = (
            select_capture_backend(explicit=fallback_backend)
            if fallback_backend and fallback_backend.strip()
            else None
        )
        self._create_backend = create_backend
        self._backends = dict(backends or {})
        # Injected adapters belong to the runtime; the selector owns only those
        # it creates lazily, even if the factory returns the same adapter twice.
        self._borrowed_ids = {id(backend) for backend in self._backends.values()}
        self._owned_backends: dict[int, CaptureBackend] = {}
        self._closed = False

    def _backend(self, selected: str) -> CaptureBackend:
        if self._closed:
            raise CaptureBackendUnavailableError()
        backend = self._backends.get(selected)
        if backend is not None:
            return backend
        try:
            backend = self._create_backend(selected)
        except BackendUnavailableError as exc:
            raise CaptureBackendUnavailableError() from exc
        self._backends[selected] = backend
        if id(backend) not in self._borrowed_ids:
            self._owned_backends[id(backend)] = backend
        return backend

    def close(self) -> None:
        """Close every owned adapter once, attempting all on partial failure."""
        self._closed = True
        owned, self._owned_backends = self._owned_backends, {}
        error: Exception | None = None
        for backend in owned.values():
            try:
                backend.close()
            except Exception as exc:
                if error is None:
                    error = exc
        if error is not None:
            raise error

    def capture(
        self,
        *,
        requested_backend: str | None = None,
        region: CaptureRegion | None = None,
        target: str | Mapping[str, Any] | None = None,
        monitor: int | None = None,
    ) -> CaptureFrame:
        """Capture from the requested adapter or declared automatic fallback."""
        explicit = requested_backend is not None
        requested_label = _requested_backend_label(
            requested_backend if explicit else self._configured_backend
        )
        selected = select_capture_backend(
            explicit=requested_backend if explicit else self._configured_backend
        )
        fallback_used = False
        try:
            backend = self._backend(selected)
        except CaptureBackendUnavailableError:
            if explicit or not self._fallback_backend or self._fallback_backend == selected:
                raise
            selected = self._fallback_backend
            backend = self._backend(selected)
            fallback_used = True
        frame = backend.capture(region=region, target=target, monitor=monitor)
        return adapt_capture_frame(
            frame,
            requested_backend=requested_label,
            selected_backend=selected,
            fallback_used=fallback_used,
        )


def select_capture_backend(
    configured: str | None = None, explicit: str | None = None
) -> str:
    """Resolve configured < explicit capture backend precedence."""
    for value in (explicit, configured):
        if value and str(value).strip():
            normalized = str(value).strip().casefold()
            return {"wgc": "native", "dxgi": "native", "sidecar": "native"}.get(normalized, normalized)
    return DEFAULT_CAPTURE_BACKEND


class MssCaptureBackend:
    """Persistent mss adapter initialized only by an explicit factory call."""

    name = "mss"

    def __init__(
        self, *, module_loader: Callable[[str], Any] = importlib.import_module
    ) -> None:
        try:
            self._module = module_loader("mss")
            self._context = self._module.mss()
        except Exception as exc:
            status = BackendStatus(
                name=self.name,
                state=AvailabilityState.UNAVAILABLE,
                reason=f"mss initialization failed ({type(exc).__name__})",
                capabilities=CAPTURE_CAPABILITIES[self.name],
            )
            raise BackendUnavailableError(status) from None

    def capture(
        self,
        *,
        region: CaptureRegion | None = None,
        target: str | Mapping[str, Any] | None = None,
        monitor: int | None = None,
    ) -> CaptureFrame:
        """Capture desktop/monitor/region pixels as packed RGB bytes."""
        if target is not None and target not in ("desktop", "monitor"):
            raise ValueError("mss supports desktop, monitor, or region targets")
        monitors = list(self._context.monitors)
        if region is not None:
            capture_target: Mapping[str, int] = region.as_monitor()
        else:
            index = 1 if monitor is None and len(monitors) > 1 else int(monitor or 0)
            if index < 0 or index >= len(monitors):
                raise ValueError(f"monitor index outside available range: {index}")
            capture_target = monitors[index]
        _checked_capture_dimensions(
            capture_target.get("width", 0), capture_target.get("height", 0)
        )
        shot = self._context.grab(capture_target)
        width = int(shot.width)
        height = int(shot.height)
        try:
            _checked_capture_dimensions(width, height)
        except ValueError as exc:
            raise RuntimeError(
                f"mss returned invalid capture dimensions: {exc}"
            ) from None
        data = bytes(shot.rgb)
        expected = width * height * 3
        if len(data) != expected:
            raise RuntimeError(
                f"mss returned {len(data)} bytes; expected {expected} RGB bytes"
            )
        return CaptureFrame(
            backend=self.name,
            width=width,
            height=height,
            stride=width * 3,
            pixel_format="RGB8",
            data=data,
        )

    def monitors(self) -> list[dict[str, int]]:
        """Return mss monitor metadata without capturing pixels."""
        rows: list[dict[str, int]] = []
        for monitor in list(getattr(self._context, "monitors", [])):
            if isinstance(monitor, Mapping):
                row: dict[str, int] = {}
                for key in ("left", "top", "width", "height"):
                    if key in monitor:
                        row[key] = int(monitor[key])
                if row:
                    rows.append(row)
        return rows

    def close(self) -> None:
        """Release the persistent mss context."""
        close = getattr(self._context, "close", None)
        if callable(close):
            close()


class NativeCaptureBackend:
    """Capture adapter over an explicitly enabled native sidecar client."""

    name = "native"

    def __init__(self, client: Any) -> None:
        self._client = client

    def capture(
        self,
        *,
        region: CaptureRegion | None = None,
        target: str | Mapping[str, Any] | None = None,
        monitor: int | None = None,
    ) -> CaptureFrame:
        if region is not None:
            raise ValueError("native capture does not accept arbitrary regions")
        if monitor not in {None, 0, 1}:
            raise ValueError("native capture currently selects the primary monitor")
        native_target: str | Mapping[str, Any] = target or "monitor"
        frame = self._client.capture(native_target)
        return CaptureFrame(
            backend=self.name,
            width=frame.width,
            height=frame.height,
            stride=frame.stride,
            pixel_format=frame.pixel_format,
            data=frame.data,
        )

    def close(self) -> None:
        self._client.close()


class CaptureBackendFactory:
    """Probe and construct capture backends with no import-time GUI loading."""

    def __init__(
        self,
        *,
        finder: ModuleFinder | None = None,
        module_loader: Callable[[str], Any] = importlib.import_module,
    ) -> None:
        self._finder = finder
        self._module_loader = module_loader

    @staticmethod
    def normalize_name(name: str | None) -> str:
        return select_capture_backend(explicit=name)

    def probe(
        self,
        name: str | None = None,
        *,
        platform_name: str | None = None,
        native_config: Any = None,
    ) -> BackendStatus:
        """Describe backend state without importing its optional dependency."""
        normalized = self.normalize_name(name)
        capabilities = CAPTURE_CAPABILITIES.get(normalized, ())
        if normalized not in CAPTURE_CAPABILITIES:
            return BackendStatus(
                name=normalized,
                state=AvailabilityState.UNAVAILABLE,
                reason=f"unknown capture backend: {normalized}",
            )
        if normalized == "native":
            from winact_mcp.extensions.native import (
                NativeSidecarConfig,
                probe_sidecar,
            )

            config = native_config or NativeSidecarConfig()
            return probe_sidecar(config, platform_name=platform_name)
        if not is_windows(platform_name):
            return unsupported_windows_status(
                normalized,
                value=platform_name,
                capabilities=capabilities,
            )
        if normalized == "mss":
            kwargs = {"finder": self._finder} if self._finder is not None else {}
            if not module_available("mss", **kwargs):
                return BackendStatus(
                    name=normalized,
                    state=AvailabilityState.UNAVAILABLE,
                    reason="mss is not installed",
                    capabilities=capabilities,
                )
            return BackendStatus(
                name=normalized,
                state=AvailabilityState.AVAILABLE,
                reason="backend is available",
                capabilities=capabilities,
            )
        raise AssertionError(f"unhandled capture backend: {normalized}")

    def create(
        self,
        name: str | None = None,
        *,
        platform_name: str | None = None,
        native_config: Any = None,
    ) -> CaptureBackend:
        """Explicitly initialize a validated capture backend."""
        status = self.probe(
            name,
            platform_name=platform_name,
            native_config=native_config,
        )
        status.require_available()
        if status.name == "mss":
            return MssCaptureBackend(module_loader=self._module_loader)
        from winact_mcp.extensions.native import NativeSidecarFactory

        client = NativeSidecarFactory(native_config).create(platform_name=platform_name)
        return NativeCaptureBackend(client)


__all__ = [
    "CAPTURE_CAPABILITIES",
    "DEFAULT_CAPTURE_BACKEND",
    "MAX_CAPTURE_HEIGHT",
    "MAX_CAPTURE_PIXELS",
    "MAX_CAPTURE_WIDTH",
    "CaptureBackend",
    "CaptureBackendMismatchError",
    "CaptureBackendSelector",
    "CaptureBackendUnavailableError",
    "CaptureBackendFactory",
    "CaptureFrame",
    "CaptureRegion",
    "MssCaptureBackend",
    "NativeCaptureBackend",
    "select_capture_backend",
    "adapt_capture_frame",
]
