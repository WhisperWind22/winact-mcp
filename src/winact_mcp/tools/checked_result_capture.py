"""The before/after capture lifecycle for a single checked action."""

from __future__ import annotations

from dataclasses import replace

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_images import comparison_sheet, crop_sheet, validate_named_regions
from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.core.region_capture import NamedRegion
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameRefusal, FrameStore, Rectangle
from winact_mcp.tools.checked_images import _TARGET_FAILURES, _capture_metadata, _whole_frame


class ResultCapture:
    def __init__(self, target: FrameTarget, frames: FrameStore, lease: ControlLeaseManager,
                 original: Frame, regions: list[NamedRegion] | None, *, compare_regions: bool) -> None:
        self._target = target
        self._frames = frames
        self._lease = lease
        self._original = original
        self._compare_regions = compare_regions
        self._before_failure: str | None = None
        self._pair_regions: tuple[CaptureRegion, ...] = ()
        self._scope = original.region
        self._crops: list[tuple[str, Rectangle]] = []
        if regions is not None:
            validate_named_regions(regions, paired=compare_regions)
            self._scope = target.result_scope(original, list(regions))
            dx = original.window.bounds.left - self._scope.left
            dy = original.window.bounds.top - self._scope.top
            self._crops = [
                (r.id, Rectangle(left=r.left + dx, top=r.top + dy, width=r.width, height=r.height)) for r in regions
            ]

    def check_before(self) -> None:
        """Check paired evidence after target validation and before input."""
        if self._compare_regions:
            scope = self._scope
            self._pair_regions = tuple(
                CaptureRegion(scope.left + r.left, scope.top + r.top, r.width, r.height) for _, r in self._crops
            )
            self._before_failure = self._before_failure_reason()

    def _before_failure_reason(self) -> str | None:
        frame, regions = self._original, self._pair_regions
        old = frame.region
        left, top = min(r.left for r in regions), min(r.top for r in regions)
        right = max(r.left + r.width for r in regions)
        bottom = max(r.top + r.height for r in regions)
        if (left < old.left or top < old.top or right > old.left + old.width or bottom > old.top + old.height):
            return "before_not_comparable"
        failure = self._target.regions_unoccluded(frame, regions)
        if failure is not None:
            return f"before_{failure}"
        # Check the original observation against a newly ownership-checked
        # capture. A clear Z-order now cannot certify old foreign pixels.
        try:
            current = self._target.capture(CaptureRegion(left, top, right - left, bottom - top))
        except (OSError, FrameRefusal):
            return "before_capture_unavailable"
        failure = self._target.regions_unoccluded(frame, regions)
        if failure is not None:
            return f"before_{failure}"
        frame.check_age()
        self._lease.check_expiry()
        for r in regions:
            x, y = r.left - left, r.top - top
            original_x, original_y = r.left - old.left, r.top - old.top
            if not same_pixels(
                current[y:y + r.height, x:x + r.width],
                frame.pixels[original_y:original_y + r.height, original_x:original_x + r.width],
            ):
                return "before_changed"
        return None

    def attach(self, op: CheckedAction, *, settle_ms: int, hide: bool, panel_guard: Rectangle | None) -> None:
        """Capture and publish a result without changing the delivery outcome."""
        original, scope, crops = self._original, self._scope, self._crops
        try:
            regions = tuple(r for _, r in crops)
            failure = self._before_failure
            check_pair = self._compare_regions and failure is None and op.data["input_sent"] is True

            def check_evidence() -> None:
                nonlocal failure
                if failure is None:
                    reason = self._target.regions_unoccluded(original, self._pair_regions)
                    if reason is not None:
                        failure = f"after_{reason}"

            fresh = op.result_frame(scope, settle_ms, regions, check_evidence=check_evidence if check_pair else None)
            guards = original.guards + ((panel_guard,) if panel_guard is not None else ())
            dx, dy = original.region.left - scope.left, original.region.top - scope.top
            if guards and (dx or dy):
                guards = tuple(Rectangle(left=r.left + dx, top=r.top + dy, width=r.width, height=r.height)
                               for r in guards)
            fresh = replace(fresh, guards=guards or regions or (_whole_frame(fresh),),
                            required_guard_count=original.required_guard_count)
            details = _capture_metadata(fresh)
            pixels = None
            comparison = None
            if check_pair and failure is None:
                comparison = comparison_sheet(original, fresh, crops)
            if comparison is not None:
                pairs, pixels = comparison
                details["evidence_pair"] = {
                    "operation_id": op.data["operation_id"], "status": "captured", "actionable": False,
                    "regions": pairs,
                }
            else:
                if self._compare_regions:
                    op.data["evidence_pair"]["reason"] = (
                        failure or "before_not_comparable" if op.data["input_sent"] is True else "input_not_sent"
                    )
                if not hide:
                    if crops:
                        details["regions"], pixels = crop_sheet(fresh, crops)
                    else:
                        pixels = fresh.pixels
            key = self._frames.issue(fresh, retain_image=not crops)
            if not crops:
                details["image_ref"] = self._frames.image_ref(key)
            op.data.update(details, frame_id=key, result_frame_status="captured")
            op.last = pixels
        except ControlLeaseExpiredError:
            op.data["result_frame_status"] = "control_lease_expired"
        except FrameRefusal as exc:
            if str(exc) in _TARGET_FAILURES:
                self._frames.discard(reason=str(exc))
            op.data["result_frame_status"] = str(exc)
        except Exception:
            op.data["result_frame_status"] = "capture_unavailable"
