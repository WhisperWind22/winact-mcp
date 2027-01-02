"""Foreground-bound GW2 HUD and transition observations; never issue action frames."""

from __future__ import annotations

import ntpath
import time
from typing import Annotated, Any

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.core.frame_images import overview
from winact_mcp.core.frame_target import ForegroundChanged, FrameTarget
from winact_mcp.core.native_calibration import observed_dpi
from winact_mcp.extensions.gw2_hud import Destination, HudFrame, Layouts, PositiveId, unknown_fields
from winact_mcp.extensions.gw2_state import read_state
from winact_mcp.ocr.reading import Language
from winact_mcp.schemas import ImageToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.checked_images import _image
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _capture_frame

_Hwnd = Annotated[StrictInt, Field(gt=0, description="Expected foreground Guild Wars 2 HWND.")]
_Pid = Annotated[PositiveId, Field(description="Expected Guild Wars 2 process ID; MumbleLink must report the same PID.")]
_Calibration = Annotated[Layouts, Field(description="One to six layouts in native window pixels, with optional monitor DPI.")]
_PROCESSES = frozenset({"gw2-64.exe", "gw2.exe"})


def _process_name(value: str) -> str:
    return ntpath.basename(value).casefold()


class _Capture:
    def __init__(self, ctx: ToolContext, tool: str, hwnd: int, pid: int) -> None:
        self.ctx, self.hwnd, self.pid = ctx, hwnd, pid
        args = {"hwnd": hwnd, "pid": pid}
        if not all(ctx.check_policy(name, args) for name in (tool, "active_window", "observe", "screenshot", "gw2_state")):
            raise FrameRefusal("policy_denied")
        self.target = FrameTarget(ctx.backends, lambda region: _capture_frame(ctx, region=region.as_monitor()))

    def fresh(self, prior: Frame | None) -> Frame:
        if prior is not None:
            self.target.check(prior)
        foreground = self.ctx.backends["active_window"]()
        if foreground.get("hwnd") != self.hwnd:
            raise FrameRefusal("focus_lost")
        if foreground.get("process_id") != self.pid:
            raise FrameRefusal("target_changed")
        if _process_name(foreground.get("process") or "") not in _PROCESSES:
            raise FrameRefusal("unsupported_process")
        if not foreground.get("visible") or foreground.get("minimized") or not foreground.get("rect"):
            raise FrameRefusal("focus_lost")
        window = CaptureRegion.from_mapping(foreground["rect"])
        # Refuse clipped windows: a native-window calibration must not move with a clipped capture.
        scope = Rectangle(left=0, top=0, width=window.width, height=window.height)
        frame = self.target.observe(self.hwnd, scope, actionable=False, visible_regions=(scope,))
        if (frame.window.pid != self.pid or frame.window.bounds != window or
                _process_name(frame.window.process) not in _PROCESSES or
                (prior is not None and frame.window != prior.window)):
            raise FrameRefusal("target_changed")
        return frame

    def sample(self, frame: Frame, layouts: Layouts, deadline: float) -> HudFrame:
        dpi = observed_dpi(self.ctx, frame) if any(p.dpi is not None for p in layouts) else None
        shot = HudFrame(self.ctx, frame, layouts, {}, dpi=dpi)
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining > 0 and shot.phase()[0] != "loading":
            shot.telemetry = read_state(self.pid, timeout_ms=min(350, remaining))
        self.target.check(frame)
        return shot


def _reason(exc: Exception) -> str:
    if isinstance(exc, (ActionTargetMismatchError, ForegroundChanged)):
        return "focus_lost"
    if isinstance(exc, DisplayTopologyUnavailable):
        return "display_topology_unavailable"
    if isinstance(exc, FrameRefusal):
        return {"target_mismatch": "focus_lost", "window_or_display_changed": "target_changed"}.get(str(exc), str(exc))
    return "observation_unavailable"


def _result(tool: str, hwnd: int, pid: int, data: dict[str, Any], frame: Frame | None,
            *, include_frame: bool = True, error: str | None = None) -> ImageToolResultEnvelope:
    data = {"input_sent": False, "actionable": False, "coordinate_space": "window_physical_px",
            "hwnd": hwnd, "process_id": pid, **data}
    pixels = None
    if frame is not None:
        data.update(captured_at=frame.captured_at, width=frame.region.width, height=frame.region.height)
        if include_frame:
            try:
                pixels = overview(frame.pixels)
            except (ImportError, OSError, ValueError):
                data["image_unavailable"] = True
            else:
                data.update(image_scale_x=pixels.shape[1] / frame.region.width,
                            image_scale_y=pixels.shape[0] / frame.region.height)
    return _image(tool, data, pixels, error=error)


def handlers(ctx: ToolContext) -> dict[str, ToolHandler]:
    def gw2_hud(
        hwnd: _Hwnd, pid: _Pid, layouts: _Calibration, language: Language = "auto",
        timeout_ms: Annotated[StrictInt, Field(ge=300, le=5000, description="Budget for this one-frame reading.")] = 1500,
        include_frame: StrictBool = False,
    ) -> ImageToolResultEnvelope:
        """Read a calibrated HUD from one foreground frame: matching on-foot profession/spec or Skyscale; no input."""
        tool = "gw2_hud"
        frame = None
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            capture = _Capture(ctx, tool, hwnd, pid)
            frame = capture.fresh(None)
            shot = capture.sample(frame, layouts, deadline)
            data = shot.snapshot(language, deadline)
            capture.target.check(frame)
        except Exception as exc:
            reason = _reason(exc)
            at = frame.captured_at if frame is not None else None
            return _result(tool, hwnd, pid, {
                "phase": "unknown", "phase_reason": reason, "fields": unknown_fields(reason, at),
                "combat_readout": {"coverage": "unavailable", "reason": reason},
                "in_combat": {"source": "mumble_link", "status": "unknown", "captured_at": at, "value": None},
            }, None, error=reason)
        return _result(tool, hwnd, pid, data, frame, include_frame=include_frame)

    def gw2_wait_transition(
        hwnd: _Hwnd, pid: _Pid, layouts: _Calibration, destination: Destination,
        timeout_ms: Annotated[StrictInt, Field(ge=100, le=30000)] = 5000,
        poll_ms: Annotated[StrictInt, Field(ge=50, le=1000)] = 150,
        return_on_loading: StrictBool = False,
        include_frame: Annotated[StrictBool, Field(description="Attach the final overview. False still verifies native frames and telemetry.")] = True,
    ) -> ImageToolResultEnvelope:
        """Wait for the calibrated destination, or report loading, occlusion, lost focus, or timeout; no input."""
        tool = "gw2_wait_transition"
        started = time.monotonic()
        deadline = started + timeout_ms / 1000
        frame: Frame | None = None
        phase, phase_reason, changed_at = "unknown", None, None
        ready_tick = None

        def finish(outcome: str, reason: str | None = None, *, error: str | None = None) -> ImageToolResultEnvelope:
            now = time.monotonic()
            return _result(tool, hwnd, pid, {
                "outcome": outcome, "reason": reason, "phase": phase, "phase_reason": phase_reason,
                "elapsed_ms": int((now - started) * 1000), "last_phase_changed_at": changed_at,
                "last_phase_change_elapsed_ms": int((changed_at - started) * 1000) if changed_at is not None else None,
                "capture_available": frame is not None, "destination_region": destination.ready.region.model_dump(),
            }, frame, include_frame=include_frame, error=error)

        try:
            capture = _Capture(ctx, tool, hwnd, pid)
            while time.monotonic() < deadline:
                try:
                    frame = capture.fresh(frame)
                except FrameRefusal as exc:
                    if str(exc) != "cursor_moved":
                        raise
                    # The cursor is not a loading signal. Discard this sample and require a fresh pair again.
                    ready_tick = None
                else:
                    shot = capture.sample(frame, layouts, deadline)
                    next_phase, reason = shot.transition(destination)
                    if next_phase == "ready":
                        # Require a second positive frame with a new tick and unchanged world/scale.
                        tick = shot.telemetry.get("tick")
                        current = (shot.telemetry.get("map_id"), shot.telemetry.get("ui_size"), tick)
                        if (time.monotonic() >= deadline or type(tick) is not int or
                                ready_tick is None or current[:2] != ready_tick[:2] or current == ready_tick):
                            next_phase = "confirming_ready"
                        ready_tick = current if type(tick) is int else None
                    else:
                        ready_tick = None
                    if next_phase != phase or changed_at is None:
                        changed_at = frame.captured_at
                    phase, phase_reason = next_phase, reason
                    if time.monotonic() >= deadline:
                        break
                    if phase in {"occluded", "ready"} or (phase == "loading" and return_on_loading):
                        return finish(phase, reason)
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_ms / 1000, remaining))
        except Exception as exc:
            reason = _reason(exc)
            if reason in {"focus_lost", "target_changed"}:
                return finish(reason, reason)
            if reason == "occluded":
                return finish("occluded", "window_occluded")
            return finish("unavailable", reason, error=reason)
        return finish("timeout", "deadline_expired")

    return {"gw2_hud": gw2_hud, "gw2_wait_transition": gw2_wait_transition}
