"""Non-replayable actions on validated frames. Never put pixels or copied text in receipts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionPlan, CaptureObservation, bounded_action_receipt
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.tools.context import ToolContext


class CheckedAction:
    def __init__(self, context: ToolContext, target: FrameTarget, frame: Frame,
                 token: str, timeout: int, data: dict[str, Any]) -> None:
        self.context = context
        self.target = target
        self.frame = frame
        self.token = token
        self.timeout = timeout
        self.data = data
        self.last: Any = None

    def click(self, x: int, y: int, guard: Rectangle, effect: Rectangle,
              rgb: tuple[int, int, int] | None) -> None:
        baseline = effect.crop(self.frame.pixels)
        condition: dict[str, Any] = {"kind": "changed"}
        if rgb is not None:
            if any(not 0 <= channel <= 255 for channel in rgb):
                raise FrameRefusal("invalid_rgb")
            point = (effect.width // 2, effect.height // 2)
            if same_pixels(baseline[point[1], point[0]], rgb):
                raise FrameRefusal("already_matched")
            condition = {"kind": "color", "point": point, "rgb": rgb, "tolerance": 0}
        self.data["effect"] = effect.model_dump()
        self.execute((x, y), (guard, self.frame.patch(x, y), effect),
                     baseline=baseline, observe=lambda: self.target.crop(self.frame, effect),
                     condition=condition)

    def execute(self, point: Point, regions: tuple[Rectangle, ...], *,
                endpoint: Point | None = None, baseline: Any = None,
                observe: Callable[[], Any] | None = None,
                condition: dict[str, Any] | None = None,
                references: Mapping[Rectangle, Rectangle] | None = None,
                pixel_match: Callable[[Any, Any], bool] = same_pixels,
                before_copy: Callable[[], None] | None = None, hover: bool = False) -> None:
        context, frame = self.context, self.frame
        start = frame.screen(point)
        end = frame.screen(endpoint) if endpoint else None
        points = (start, end) if end else (start,)
        for region in regions:
            region.crop(frame.pixels)
        primitive = "hotkey" if before_copy else "drag" if end else "click"
        keys = ["ctrl", "c"] if before_copy else []
        args: dict[str, Any]
        if hover:
            primitive = "mouse_move_relative"
            args = {"dx": start[0] - frame.cursor[0], "dy": start[1] - frame.cursor[1]}
        elif keys:
            args = {"keys": keys}
        elif end:
            args = {"button": "left", "start_x": start[0], "start_y": start[1], "end_x": end[0], "end_y": end[1]}
        else:
            args = {"button": "left", "x": start[0], "y": start[1], "clicks": 1, "force": False}
        check = inputs.preflight(context, primitive, args, x=start[0], y=start[1],
                                 expected_hwnd=frame.window.hwnd, fail_on_mismatch=True,
                                 require_control_lease=True, control_lease_token=self.token)
        if isinstance(check, ToolResultEnvelope):
            raise FrameRefusal(check.error or "input_refused")
        if inputs.action_engine(context) is None:
            raise FrameRefusal("action_engine_unavailable")
        prepared = inputs.validated_backend(context, primitive, None, keys=keys, button=None if keys or hover else "left")
        if isinstance(prepared, ToolResultEnvelope):
            raise FrameRefusal(prepared.error or "input_unavailable")
        name, backend = prepared
        coords = tuple(CoordinateRequest("virtual_physical_px", *p) for p in points)
        plan = ActionPlan(tool=primitive, coordinates=coords[0], additional_coordinates=coords[1:],
                          expected_hwnd=frame.window.hwnd, fail_on_mismatch=True,
                          verification_enabled=observe is not None, verification=condition,
                          verification_timeout_ms=self.timeout, idempotent=False, max_retries=0)
        refusal: str | None = None

        def validate(cursor: Point) -> None:
            self.target.validate(frame, regions, points, cursor, references or {}, pixel_match=pixel_match)
            inputs.lease(context).check_expiry()

        def deliver(_: Any, held: Any) -> dict[str, Any] | None:
            nonlocal refusal
            receipt = None
            try:
                validate(frame.cursor)
                self.data["last_confirmed_step"] = "preflight" if not frame.pending else "picked"
                if hover:
                    self.data["input_sent"] = None
                    backend.move_to(*start, 0.0)
                    self.data.update(input_sent=True, last_confirmed_step="hovered")
                    return None
                if before_copy:
                    self.data["input_sent"] = None
                    backend.move_to(*start, 0.0)
                    self.data.update(input_sent=True, last_confirmed_step="hovered")
                    before_copy()
                    for key in keys:
                        held.key_down(key, name)
                    backend.hotkey(*keys)
                    for key in keys:
                        held.key_up(key, name)
                elif end:
                    self.data["input_sent"] = None
                    receipt = inputs.shared_drag_delivery(
                        backend=backend, registry=held, backend_name=name, start_x=start[0], start_y=start[1],
                        end_x=end[0], end_y=end[1], button="left", duration=0.05, hold_before=0,
                        hold_after=0, move_steps=1, sleep_fn=lambda delay: inputs.sleep(context, delay),
                        before_press=lambda: validate(start),
                    )
                else:
                    # Moving the pointer can itself open a menu or replace the target.
                    if frame.cursor != start:
                        backend.move_to(*start, 0.0)
                        self.data["pointer_moved"] = True
                        validate(start)
                    self.data["input_sent"] = None
                    held.mouse_down("left", name)
                    backend.click(None, None, clicks=1, interval=0, button="left")
                    held.mouse_up("left", name)
                self.data.update(input_sent=True, last_confirmed_step="copy_sent" if keys else "input_sent")
                return receipt
            except FrameRefusal as exc:
                refusal = str(exc)
                raise

        def after() -> CaptureObservation:
            nonlocal refusal
            assert observe is not None
            try:
                self.target.check(frame)
                sample = observe()
                self.target.check(frame)
                if self.target.cursor() != (end or start):
                    raise FrameRefusal("cursor_moved")
                self.last = sample
                return CaptureObservation(value=self.last, evidence={})
            except FrameRefusal as exc:
                refusal = str(exc)
                raise

        result = inputs.execute_input_plan(
            context, plan, deliver_fn=deliver,
            before_fn=lambda: CaptureObservation(value=baseline, evidence={}),
            after_fn=after, backend_resolver=lambda _: backend,
        )
        self.data["action_receipt"] = bounded_action_receipt(result)
        if "observation" in result.evidence:
            self.data["observation"] = result.evidence["observation"]
        if result.status != "COMPLETED":
            raise FrameRefusal(refusal or result.status.lower())
        if observe is not None:
            self.data.update(effect_verified=True, last_confirmed_step="verified")
