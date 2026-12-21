"""Read-only crops of HWND-bound frames for explicitly named visible windows."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import secrets
import time
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_WIDTH, CaptureRegion
from winact_mcp.core.display_topology import DisplayTopologySnapshot
from winact_mcp.core.region_capture import NamedRegion
from winact_mcp.extensions.native.sidecar import (
    NativeSidecarError, NativeSidecarFrame, NativeSidecarTimeout, NativeSidecarWindowUnavailable,
)
from winact_mcp.state.frames import FrameRefusal

_MAX_REGIONS = 16
_MAX_SHEET_PIXELS = 2_000_000
# The native capture protocol bounds BGRA8 frames to one 4K shared-memory slot.
_MAX_SOURCE_PIXELS = 3840 * 2160


class WindowCrop(NamedRegion):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$", description="Region name, unique within this window.")
    left: int = Field(ge=0, description="Horizontal offset from the window rectangle in physical pixels.")
    top: int = Field(ge=0, description="Vertical offset from the window rectangle in physical pixels.")
    width: int = Field(gt=0, description="Crop width in physical pixels.")
    height: int = Field(gt=0, description="Crop height in physical pixels.")


class WindowCaptureTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    hwnd: StrictInt = Field(gt=0, lt=2**64, description="Exact top-level window handle from window_list; never activated.")
    pid: StrictInt = Field(gt=0, lt=2**32, description="Expected process_id from window_list; no fallback on mismatch.")
    regions: list[WindowCrop] = Field(min_length=1, max_length=_MAX_REGIONS, description=(
        "Named physical-pixel crops relative to this window. Each crop must be fully visible on one monitor."
    ))


WindowTargets = Annotated[list[WindowCaptureTarget], Field(
    min_length=2, max_length=4, description=(
        "Opt in to read-only crops of 2–4 distinct visible windows. Omit hwnd and regions at the top level. "
        "At most 16 crops in total; the vertical sheet is limited to 2,000,000 pixels and 16,384 per side. "
        "Samples are sequential, not simultaneous; inspect each target status and crop timestamps. "
        "No activation, lease token, or input-authorizing frame is used."
    ),
)]


def _unix_ms() -> int:
    return time.time_ns() // 1_000_000


def _check_layout(targets: list[WindowCaptureTarget]) -> None:
    if len({target.hwnd for target in targets}) != len(targets):
        raise FrameRefusal("duplicate_capture_target")
    if sum(len(target.regions) for target in targets) > _MAX_REGIONS or any(
        len({r.id for r in target.regions}) != len(target.regions) for target in targets
    ):
        raise FrameRefusal("invalid_regions")
    width = max(r.width for target in targets for r in target.regions)
    height = sum(r.height for target in targets for r in target.regions)
    if width > MAX_CAPTURE_WIDTH or height > MAX_CAPTURE_HEIGHT or width * height > _MAX_SHEET_PIXELS:
        raise FrameRefusal("regions_too_large")


def _window(inspect: Callable[[int], dict[str, Any]], target: WindowCaptureTarget) -> dict[str, Any]:
    row = inspect(target.hwnd)
    if row.get("process_id") != target.pid or not row.get("thread_id"):
        raise FrameRefusal("target_mismatch")
    if row.get("minimized") is True:
        raise FrameRefusal("window_minimized")
    if row.get("visible") is not True:
        raise FrameRefusal("window_hidden")
    if row.get("unsupported_surface"):
        raise FrameRefusal("window_surface_unsupported")
    return row


def _scope(region: WindowCrop, row: dict[str, Any], topology: DisplayTopologySnapshot) -> CaptureRegion:
    x, y, right, bottom = row["bounds"]
    left, top = x + region.left, y + region.top
    end_x, end_y = left + region.width, top + region.height
    vis_l, vis_t, vis_r, vis_b = row["visible_bounds"]
    if not (max(x, vis_l) <= left < end_x <= min(right, vis_r)
            and max(y, vis_t) <= top < end_y <= min(bottom, vis_b)):
        raise FrameRefusal("outside_window")
    for monitor in topology.monitors:
        ml, mt, mr, mb = monitor.bounds
        if ml <= left < end_x <= mr and mt <= top < end_y <= mb:
            # DWM extended bounds are rectangular even with rounded corners.
            # Keep crops out of corner squares without trimming the requested pixels.
            edge = (16 * max(monitor.dpi_x, monitor.dpi_y) + 95) // 96
            if ((left < vis_l + edge or end_x > vis_r - edge)
                    and (top < vis_t + edge or end_y > vis_b - edge)):
                raise FrameRefusal("window_corner_unverified")
            return CaptureRegion(left, top, region.width, region.height)
    raise FrameRefusal("outside_monitor")


def _sample(
    backends: Mapping[str, Any], native: Mapping[str, Any], target: WindowCaptureTarget,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], Any]]]:
    backend = backends.get("windows")
    coordinates = getattr(backend, "physical_capture_coordinates", None)
    capture = getattr(backend, "capture_window_pixels", None)
    inspect = getattr(backend, "visible_capture_window", None)
    unoccluded = getattr(backend, "regions_unoccluded", None)
    if not callable(inspect) or not callable(unoccluded):
        raise FrameRefusal("ownership_unavailable")
    if not callable(coordinates):
        raise FrameRefusal("window_dpi_unavailable")
    if not callable(capture):
        raise FrameRefusal("window_sidecar_unavailable")
    snapshot = backends["display_topology"].snapshot
    with coordinates():
        return _sample_physical(target, native, inspect, unoccluded, capture, snapshot)


def _sample_physical(
    target: WindowCaptureTarget,
    native: Mapping[str, Any],
    inspect: Callable[[int], dict[str, Any]],
    unoccluded: Callable[[int, tuple[CaptureRegion, ...]], bool],
    capture: Callable[[int, Mapping[str, Any]], NativeSidecarFrame],
    snapshot: Callable[[], DisplayTopologySnapshot],
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], Any]]]:
    topology = snapshot()
    window = _window(inspect, target)
    scopes = tuple(_scope(region, window, topology) for region in target.regions)

    def guard(regions: tuple[CaptureRegion, ...]) -> None:
        try:
            clear = unoccluded(target.hwnd, regions)
        except Exception:
            raise FrameRefusal("ownership_unavailable") from None
        if _window(inspect, target) != window or snapshot().generation != topology.generation:
            raise FrameRefusal("window_or_display_changed")
        if clear is not True:
            raise FrameRefusal("occluded" if clear is False else "ownership_unavailable")

    x, y, right, bottom = window["visible_bounds"]
    width, height = right - x, bottom - y
    if not (0 < width <= MAX_CAPTURE_WIDTH and 0 < height <= MAX_CAPTURE_HEIGHT
            and width * height <= _MAX_SOURCE_PIXELS):
        raise FrameRefusal("window_surface_too_large")
    guard(scopes)
    started = _unix_ms()
    try:
        frame = capture(target.hwnd, native)
    except NativeSidecarTimeout:
        raise FrameRefusal("window_capture_timeout") from None
    except NativeSidecarWindowUnavailable:
        raise FrameRefusal("wgc_window_item_unavailable") from None
    except NativeSidecarError:
        raise FrameRefusal("window_capture_failed") from None
    finished = _unix_ms()
    # This is a window surface, not a screen read bracketed by Z-order checks.
    # The checks reject observed drift, but a transient overlay cannot enter this buffer.
    guard(scopes)
    if (frame.width != width or frame.height != height or frame.pixel_format != "BGRA8"
            or frame.stride != 4 * width or len(frame.data) != frame.stride * height):
        raise FrameRefusal("window_capture_geometry_mismatch")

    import numpy as np

    surface = np.frombuffer(frame.data, dtype=np.uint8).reshape(height, width, 4)
    samples = []
    for region, scope in zip(target.regions, scopes, strict=True):
        left, top = scope.left - x, scope.top - y
        crop = surface[top:top + scope.height, left:left + scope.width]
        if not np.all(crop[:, :, 3] == 255):
            raise FrameRefusal("window_surface_unsupported")
        # Copy only the requested pixels, release the full source before the next HWND.
        pixels = crop[:, :, 2::-1].copy()
        samples.append(({
            "id": region.id, "origin": [scope.left, scope.top], "window_origin": [region.left, region.top],
            "started_unix_ms": started, "finished_unix_ms": finished,
        }, pixels))
    return {"status": "captured", "topology_generation": topology.generation}, samples


def capture_window_targets(
    backends: Mapping[str, Any], targets: list[WindowCaptureTarget],
) -> tuple[dict[str, Any], Any]:
    _check_layout(targets)
    native = backends.get("window_capture_native", {})
    started = _unix_ms()
    results: list[dict[str, Any]] = []
    successful: list[tuple[dict[str, Any], Any]] = []
    for target in targets:
        row: dict[str, Any] = {"hwnd": target.hwnd, "pid": target.pid, "regions": []}
        results.append(row)
        try:
            status, samples = _sample(backends, native, target)
        except Exception as exc:
            code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
            if isinstance(exc, RuntimeError) and str(exc) in ("window_dpi_unavailable", "window_sidecar_unavailable"):
                code = str(exc)
            row.update(status="unavailable", reason=code)
        else:
            row.update(status)
            row["regions"] = [entry for entry, _ in samples]
            successful.extend(samples)

    sheet = None
    if successful:
        import numpy as np

        width = max(pixels.shape[1] for _, pixels in successful)
        height = sum(pixels.shape[0] for _, pixels in successful)
        sheet = successful[0][1] if len(successful) == 1 else np.zeros((height, width, 3), dtype=np.uint8)
        offset = 0
        for entry, pixels in successful:
            h, w = pixels.shape[:2]
            if len(successful) > 1:
                sheet[offset:offset + h, :w] = pixels
            entry["sheet"] = {"left": 0, "top": offset, "width": w, "height": h}
            offset += h
    return {
        "capture_id": secrets.token_hex(16), "started_unix_ms": started, "finished_unix_ms": _unix_ms(),
        "coordinate_space": "virtual_physical_px", "scale": 1, "actionable": False, "simultaneous": False,
        "targets": results,
    }, sheet
