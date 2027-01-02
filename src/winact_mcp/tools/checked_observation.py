"""Read-only captures, action frame issuance and region comparisons."""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.frame_images import crop_sheet, delta_regions, overview
from winact_mcp.core.frame_target import TargetChanged, guard_coordinates, observation_guard_source, same_pixels
from winact_mcp.core.multi_window_capture import WindowTargets, capture_window_targets
from winact_mcp.core.region_capture import NamedRegion, capture_regions
from winact_mcp.schemas import ImageToolResultEnvelope
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, Rectangle
from winact_mcp.tools.checked_images import (
    ImageFormat, Quality, TARGET_FAILURES, capture_metadata, image_result, whole_frame,
)
from winact_mcp.tools.checked_session import CheckedSession
from winact_mcp.tools.focus import tile_bounds

Lifetime = Annotated[StrictInt, Field(ge=1, le=120)]
CaptureMode = Annotated[Literal["full", "overview", "delta", "id_only"], Field(description=(
    "Full native pixels, a read-only downscaled overview, changed native crops, or just an action frame ID."
))]
BaselineFrame = Annotated[str, Field(description=(
    "Image reference to compare in delta mode; defaults to the latest matching capture."
))]
Deduplicate = Annotated[StrictBool, Field(description=(
    "Skip an exactly repeated full image. Overview and delta modes already skip duplicate imagery."
))]
Padding = Annotated[StrictInt, Field(ge=0, le=128, description="Native pixels of context around each delta crop.")]
MaxRegions = Annotated[StrictInt, Field(ge=1, le=16, description="Above this many delta crops, return the original region.")]
GuardRegions = Annotated[list[Rectangle], Field(max_length=16, description=(
    "Frame-relative landmarks that must still match before input. ID-only defaults to guarding the captured area."
))]
IgnoreRegions = Annotated[list[Rectangle], Field(max_length=16, description=(
    "Frame-relative animated or cursor-art areas excluded from delta detection, not from action guards."
))]
OriginalRef = Annotated[str, Field(description="Retrieve native PNG by image_ref without capturing or issuing another action ID.")]


class ObservationTools:
    def __init__(self, session: CheckedSession) -> None:
        self.session = session

    def observe(self, hwnd: StrictInt, region: Rectangle | None = None, ttl_seconds: Lifetime = FRAME_TTL,
                image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                compact: StrictBool = False, capture_mode: CaptureMode = "full",
                baseline_frame_id: BaselineFrame | None = None, padding: Padding = 24, max_regions: MaxRegions = 6,
                ignore_regions: IgnoreRegions | None = None, guard_regions: GuardRegions | None = None,
                original_ref: OriginalRef | None = None, deduplicate: Deduplicate = False) -> ImageToolResultEnvelope:
        with self.session.lease.operation():
            key = None
            recovery = self.session.context.backends.get("_focus_recovery")
            scope = recovery.preview_for(hwnd) if recovery is not None else None
            if scope is None:
                recovery = None
            try:
                if recovery is not None and (
                    capture_mode != "overview" or region != scope or original_ref or image_format != "png"
                ):
                    return image_result("observe", {}, error="focus_preview_requires_exact_png")
                if not self.session.context.check_policy("observe", {}) or not self.session.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                self.session.scans.require_idle()
                if original_ref is not None:
                    frame = self.session.frames.image_reference(original_ref)
                    if hwnd != frame.window.hwnd:
                        raise FrameRefusal("image_reference_mismatch")
                    self.session.target.check(replace(frame, foreground_generation=None))
                    data = capture_metadata(frame)
                    del data["expires_in_ms"]
                    return image_result("observe", {**data, "image_ref": original_ref, "historical": True,
                                              "actionable": False}, frame.pixels)
                if capture_mode != "delta" and (baseline_frame_id is not None or ignore_regions):
                    raise FrameRefusal("delta_options_require_delta")
                actionable = capture_mode != "overview"
                capture_lease = self.session.lease.active_generation() if actionable else None
                visible = (tile_bounds(scope),) if scope is not None else ()
                if recovery is not None:
                    recovery.verify_preview()
                frame = self.session.target.observe(hwnd, region, ttl_seconds=ttl_seconds, actionable=actionable,
                                            visible_regions=visible)
                if recovery is not None:
                    recovery.verify_preview(frame)
                pixels = frame.pixels
                delta_data: dict[str, Any] = {}
                view = None
                if capture_mode == "delta":
                    pixels, frame, delta_data = self._delta(frame, ttl_seconds, baseline_frame_id, padding,
                                                            max_regions, ignore_regions or [])
                    # Pixel evidence, particularly text, must not be degraded by a lossy change crop.
                    image_format = "png"
                elif capture_mode == "id_only" or (capture_mode == "full" and compact):
                    pixels = None
                guards = tuple(guard_regions or ())
                if capture_mode == "id_only" and not guards:
                    guards = (whole_frame(frame),)
                for guard in guards:
                    guard.crop(frame.pixels)
                if guards:
                    frame = replace(frame, guards=guards, required_guard_count=len(guard_regions or ()))
                if capture_mode in {"full", "overview"} and pixels is not None:
                    view = (capture_mode, image_format, jpeg_quality if image_format != "png" else 0)
                    previous = self.session.frames.latest(frame, view=view) if (
                        recovery is None and (deduplicate or capture_mode == "overview")
                    ) else None
                    if previous is not None and same_pixels(previous[1].pixels, frame.pixels):
                        pixels = None
                        view = None
                        delta_data["same_as"] = previous[0]
                if capture_lease is not None and capture_lease != self.session.lease.active_generation():
                    capture_lease = None
                key = self.session.frames.issue(frame, retain_image=True, actionable=actionable,
                                        capture_lease_generation=capture_lease)
                data = {**capture_metadata(frame), "image_ref": self.session.frames.image_ref(key), **delta_data}
                if capture_mode == "overview":
                    # Evidence only, including when another HWND owns the lease.
                    data["actionable"] = False
                    if pixels is not None:
                        pixels = overview(pixels)
                        data.update(image_scale_x=pixels.shape[1] / frame.region.width,
                                    image_scale_y=pixels.shape[0] / frame.region.height)
                else:
                    data["frame_id"] = key
                    if guards:
                        data["guard_regions"] = [
                            {"guard_index": index, "source": observation_guard_source(frame, index),
                             "observed_region": guard_coordinates(frame, guard)}
                            for index, guard in enumerate(guards)
                        ]
                result = image_result("observe", data, pixels, image_format=image_format, jpeg_quality=jpeg_quality)
                if view is not None:
                    self.session.frames.mark_view(key, view)
                if recovery is not None and pixels is not None:
                    recovery.remember_preview(frame, data["image_ref"])
                return result
            except Exception as exc:
                if recovery is not None:
                    recovery.close()
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                if code in TARGET_FAILURES or key is not None:
                    self.session.frames.discard(None if code in TARGET_FAILURES else key, reason=code)
                data = {"target_transition": {"stage": "capture", **exc.detail}} if isinstance(exc, TargetChanged) else {}
                return image_result("observe", data, error=code)

    def _delta(self, frame: Frame, ttl: int, baseline_id: str | None, padding: int, max_regions: int,
               ignore: list[Rectangle]) -> tuple[Any, Frame, dict[str, Any]]:
        for region in ignore:
            region.crop(frame.pixels)
        if baseline_id is None:
            prior = self.session.frames.latest(frame)
            if prior is None:
                return frame.pixels, frame, {"delta_status": "baseline_unavailable"}
            baseline_id, baseline = prior
        else:
            try:
                if baseline_id.startswith("image:"):
                    baseline = self.session.frames.image_reference(baseline_id)
                else:
                    baseline = self.session.frames.reference(baseline_id)
                    baseline_id = self.session.frames.image_ref(baseline_id)
            except FrameRefusal:
                return frame.pixels, frame, {"delta_status": "baseline_unavailable"}
            if baseline.window != frame.window or baseline.region != frame.region:
                return frame.pixels, frame, {"delta_status": "baseline_mismatch"}
        # DWM/GDI screen captures do not include the hardware cursor. A second
        # sample filters brief flicker and software animation; callers can mask
        # persistent animated areas explicitly.
        inputs.sleep(self.session.context, 0.05)
        current = self.session.target.refresh(frame, frame.region, self.session.target.cursor(), ttl_seconds=ttl)
        change = delta_regions(baseline, frame, current, padding=padding, max_regions=max_regions, ignore=ignore)
        data: dict[str, Any] = {"delta_status": change.status, "baseline_frame_id": baseline_id}
        if change.motion_filtered:
            data["motion_filtered"] = True
        if change.cursor_filtered:
            data["cursor_filtered"] = True
        if change.regions:
            data["regions"], pixels = crop_sheet(current, [(str(i), r) for i, r in enumerate(change.regions, 1)])
        else:
            pixels = current.pixels if change.status.startswith("ambiguous_") else None
        return pixels, current, data

    def observe_regions(self, hwnd: StrictInt | None = None, regions: list[NamedRegion] | None = None,
                        targets: WindowTargets | None = None,
                        landmarks: Annotated[list[str], Field(min_length=1, max_length=16)] | None = None,
                        compare_to: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None
                        ) -> ImageToolResultEnvelope:
        tracked = landmarks is not None or compare_to is not None
        with self.session.lease.operation():
            try:
                if not all(self.session.context.check_policy(name, {}) for name in ("observe_regions", "observe", "screenshot")):
                    raise FrameRefusal("policy_denied")
                if tracked or targets is not None:
                    self.session.scans.require_idle()
                if targets is not None:
                    if hwnd is not None or regions is not None or tracked:
                        raise FrameRefusal("conflicting_capture_targets")
                    data, sheet = capture_window_targets(self.session.context.backends, targets)
                elif hwnd is None or (regions is None and compare_to is None):
                    raise FrameRefusal("hwnd_and_regions_required")
                elif compare_to is not None:
                    if landmarks is not None:
                        raise FrameRefusal("conflicting_comparison_options")
                    data, sheet = self.session.region_comparisons.compare(self.session.target, hwnd, compare_to, regions)
                elif landmarks is not None:
                    assert regions is not None
                    data, sheet, baseline = self.session.region_comparisons.prepare(self.session.target, hwnd, regions, landmarks)
                    result = image_result("observe_regions", data, sheet)
                    self.session.region_comparisons.remember(data["capture_id"], baseline)
                    return result
                else:
                    assert regions is not None
                    data, sheet = capture_regions(self.session.target, hwnd, regions)
                return image_result("observe_regions", data, sheet)
            except Exception as exc:
                if compare_to is not None and isinstance(exc, FrameRefusal) and str(exc) == "image_unavailable":
                    self.session.region_comparisons.discard(compare_to)
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                data = {"comparison": "unknown", "visual_required": True, "actionable": False} if tracked else {}
                return image_result("observe_regions", data, error=code)
