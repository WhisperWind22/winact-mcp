"""Capture dispatch for selector-aware and legacy injected backends."""

from __future__ import annotations

from typing import Any

from winact_mcp.backends.capture import (
    CaptureBackendUnavailableError,
    CaptureRegion,
    adapt_capture_frame,
    select_capture_backend,
)
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.timing import timed_stage
from winact_mcp.tools.context import ToolContext

MAX_BINARY_BYTES = 8 * 1024 * 1024
MAX_FRAME_PIXELS = 16_000_000


def _region(value: dict[str, Any] | None) -> CaptureRegion | None:
    return CaptureRegion.from_mapping(value) if value is not None else None


def region_in_window(region: CaptureRegion, window: CaptureRegion) -> dict[str, int]:
    return {
        "left": region.left - window.left, "top": region.top - window.top,
        "width": region.width, "height": region.height,
    }


def _capture_backend(context: ToolContext, unavailable: str = "capture backend is unavailable") -> Any:
    backend = context.backends.get("capture")
    if backend is None:
        raise RuntimeError(unavailable)
    return backend


@timed_stage("capture")
def capture_frame(
    context: ToolContext,
    *,
    region: dict[str, Any] | None = None,
    target: dict[str, Any] | int | str | None = None,
    monitor: int | None = None,
    backend: str | None = None,
) -> Any:
    """Select a backend and return a frame with capture provenance."""
    selector = context.backends.get("capture_selector")
    if selector is not None:
        return selector.capture(
            requested_backend=backend,
            region=_region(region),
            target=target,
            monitor=monitor,
        )
    capture_backend = _capture_backend(context)
    frame = capture_backend.capture(region=_region(region), target=target, monitor=monitor)
    selected = select_capture_backend(explicit=getattr(frame, "backend", "unknown"))
    if backend is not None and select_capture_backend(explicit=backend) != selected:
        raise CaptureBackendUnavailableError()
    return adapt_capture_frame(
        frame,
        requested_backend=backend or selected,
        selected_backend=selected,
        fallback_used=False,
    )


@timed_stage("capture")
def capture_direct_frame(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    target: Any = None,
    backend: str | None = None,
) -> Any:
    """Use the legacy region/target signature without selecting a backend."""
    del backend
    capture_region = _region(region)
    return _capture_backend(context).capture(region=capture_region, target=target)


def capture_region_frame(context: ToolContext, region: dict[str, Any] | None = None) -> Any:
    """Use the legacy untimed region-only signature for WoW evidence."""
    backend = _capture_backend(context, "capture_backend_unavailable")
    return backend.capture(region=_region(region))


def frame_target(context: ToolContext) -> FrameTarget:
    """Bind guarded frame capture to the same backend selection as observation."""
    return FrameTarget(context.backends, lambda region: capture_frame(context, region=region.as_monitor()))
