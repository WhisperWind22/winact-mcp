"""User-attested, read-only comparison of a cursor probe at the same screen position."""

from dataclasses import dataclass
import secrets
import time
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameRefusal, FrameStore, Rectangle

_TTL = 30


class EmptyCursorCalibration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    panel: Rectangle = Field(description="Stable panel containing the probe, surrounding clearance and panel guard.")
    probe: Rectangle = Field(description="Exact rectangle of the visually empty, cursor-centred probe.")
    panel_guard: Rectangle = Field(description="Visible, distinctive heading or active tab outside the probe clearance.")
    operator_confirmed_empty: StrictBool = Field(
        description="Human confirmed the cursor and the entire probe clearance were empty and unobscured in this view."
    )


class EmptyCursorCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    calibration_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    operator_confirmed_pointer_only: StrictBool = Field(
        description="Human confirmed only pointer motion since calibration: no buttons, keys, scrolling or panel changes."
    )


@dataclass(frozen=True, slots=True)
class _Calibration:
    id: str
    generation: str
    frame_id: str
    expires: float
    layout: EmptyCursorCalibration


def _contains(outer: Rectangle, inner: Rectangle) -> bool:
    return (outer.left <= inner.left and outer.top <= inner.top
            and outer.left + outer.width >= inner.left + inner.width
            and outer.top + outer.height >= inner.top + inner.height)


def _screen(frame: Frame, box: Rectangle) -> CaptureRegion:
    return CaptureRegion(*frame.screen((box.left, box.top)), box.width, box.height)


def _at(frame: Frame, box: Rectangle) -> bool:
    x, y = frame.cursor
    left, top = frame.screen((box.left, box.top))
    return left <= x < left + box.width and top <= y < top + box.height


class CursorCalibrations:
    """At most one outstanding user confirmation, tied to an existing frame."""

    def __init__(self, frames: FrameStore, target: FrameTarget, lease: ControlLeaseManager) -> None:
        self.frames = frames
        self.target = target
        self.lease = lease
        self._active: _Calibration | None = None

    @staticmethod
    def _frame(frame: Frame) -> None:
        if not matches_process(frame.window.process):
            raise FrameRefusal("unsupported_process")
        if frame.pending is not None:
            raise FrameRefusal("invalid_continuation")
        if frame.foreground_generation is None:
            raise FrameRefusal("foreground_monitor_unavailable")

    def _recapture(self, frame: Frame, panel: Rectangle) -> Any:
        scope = _screen(frame, panel)

        def check() -> None:
            self.target.check(frame, frame.cursor)
            if issue := self.target.regions_unoccluded(frame, (scope,)):
                raise FrameRefusal(issue)
            if self.target.cursor() != frame.cursor:
                raise FrameRefusal("cursor_moved")

        check()
        pixels = self.target.capture(scope)
        check()
        frame.check_age()
        return pixels

    def register(self, frame_id: str, frame: Frame, generation: str,
                 layout: EmptyCursorCalibration) -> dict[str, Any]:
        self._active = None
        self._frame(frame)
        if not layout.operator_confirmed_empty:
            raise FrameRefusal("cursor_operator_confirmation_required")
        panel, probe, guard = layout.panel, layout.probe, layout.panel_guard
        panel_pixels = panel.crop(frame.pixels)
        # Include the complete worst-case 2x sprite area, not just the central slot.
        x, y = probe.center
        if x < probe.width or y < probe.height:
            raise FrameRefusal("invalid_cursor_calibration_layout")
        clearance = Rectangle(left=x - probe.width, top=y - probe.height,
                              width=2 * probe.width, height=2 * probe.height)
        if not _contains(panel, clearance) or not _contains(panel, guard) or clearance.overlaps(guard):
            raise FrameRefusal("invalid_cursor_calibration_layout")
        if _at(frame, panel):
            raise FrameRefusal("cursor_over_calibration_panel")
        expires = min(frame.expires, frame.captured_at + _TTL)
        if time.monotonic() >= expires:
            raise FrameRefusal("stale_frame")
        if not same_pixels(panel_pixels, self._recapture(frame, panel)):
            raise FrameRefusal("cursor_calibration_panel_changed")
        remaining_ms = int((expires - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise FrameRefusal("stale_frame")
        key = secrets.token_hex(16)
        self._active = _Calibration(key, generation, frame_id, expires, layout)
        return {"calibration_id": key, "expires_in_ms": remaining_ms, "holding_item": None, "input_sent": False}

    def take(self, calibration_id: str, generation: str) -> _Calibration:
        """Caller has authenticated the lease and holds its operation lock."""
        baseline = self._active
        if baseline is None or baseline.id != calibration_id or baseline.generation != generation:
            raise FrameRefusal("cursor_calibration_unavailable")
        self._active = None
        return baseline

    def verify(self, frame: Frame, baseline: _Calibration, check: EmptyCursorCheck) -> dict[str, Any]:
        self._frame(frame)
        if not check.operator_confirmed_pointer_only:
            raise FrameRefusal("cursor_operator_confirmation_required")
        if time.monotonic() >= baseline.expires:
            raise FrameRefusal("stale_frame")
        original = self.frames.observation(baseline.frame_id, lease_generation=baseline.generation)
        if reason := self.lease.frame_error(original.window.hwnd, original.window.pid, original.captured_at):
            raise FrameRefusal(reason)
        if (original.window != frame.window or original.region != frame.region
                or original.foreground_generation != frame.foreground_generation):
            raise FrameRefusal("cursor_calibration_context_changed")
        if original.observation_order >= frame.observation_order:
            raise FrameRefusal("cursor_calibration_fresh_frame_required")
        panel, probe, guard = baseline.layout.panel, baseline.layout.probe, baseline.layout.panel_guard
        if frame.cursor != frame.screen(probe.center):
            raise FrameRefusal("cursor_calibration_center_mismatch")
        live = self._recapture(frame, panel)
        original.check_age()
        if time.monotonic() >= baseline.expires:
            raise FrameRefusal("stale_frame")
        data: dict[str, Any] = dict(holding_item=None, confidence=0.0, input_sent=False,
                                    cursor_position=list(probe.center), placement_valid=None,
                                    item_width=None, item_height=None, transfer_authorized=False)
        if not same_pixels(guard.crop(original.pixels), guard.crop(frame.pixels)):
            return {**data, "uncertainty_reason": "cursor_calibration_panel_changed", "evidence_stage": "panel_guard",
                    "next_step": "Check the active panel and record a new calibration; this attempt was spent."}
        observed = panel.crop(frame.pixels)
        if not same_pixels(panel.crop(original.pixels), observed):
            stage = "baseline_to_observation"
        elif not same_pixels(observed, live):
            stage = "observation_to_live"
        else:
            return {**data, "holding_item": False, "confidence": 1.0, "evidence": "operator_confirmed_same_position"}
        return {**data, "uncertainty_reason": "cursor_calibration_pixels_changed", "evidence_stage": stage,
                "next_step": "Inspect the cursor and clear overlays before recording a new empty calibration."}
