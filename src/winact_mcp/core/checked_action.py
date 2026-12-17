"""Non-replayable actions on validated frames. Never put pixels or copied text in receipts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Literal

from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionDeliveryError, ActionPlan, CaptureObservation, bounded_action_receipt
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.tools.context import ToolContext


GuardMode = Literal["strict", "relaxed", "off"]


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

    def point_input(self, point: Point, guard: Rectangle | None, mode: GuardMode, *,
                    effect: Rectangle | None = None, rgb: tuple[int, int, int] | None = None,
                    point_id: str | None = None, ctrl: bool = False,
                    button: Literal["left", "right", "middle"] = "left",
                    shift: bool = False, alt: bool = False, click: bool = False) -> None:
        """Pixel policy for explicit clicks and hover scans only, never transfers."""
        from winact_mcp.core.scan_guard import _metrics

        hover = effect is None and not click
        regions: tuple[Rectangle, ...] = ()
        if guard is not None:
            guard.crop(self.frame.pixels)
            if mode != "off":
                regions = (guard,)
        patch_slot = len(regions)
        if mode != "off":
            regions += (self.frame.patch(*point),)
        baseline: Any = None
        condition: dict[str, Any] | None = None
        if effect is not None:
            regions += (effect,)
            baseline = effect.crop(self.frame.pixels)
            condition = {"kind": "changed"}
            if rgb is not None:
                if any(not 0 <= channel <= 255 for channel in rgb):
                    raise FrameRefusal("invalid_rgb")
                center = (effect.width // 2, effect.height // 2)
                if same_pixels(baseline[center[1], center[0]], rgb):
                    raise FrameRefusal("already_matched")
                condition = {"kind": "color", "point": center, "rgb": rgb, "tolerance": 0}
            self.data["effect"] = effect.model_dump()
            if mode != "strict":
                # The verifier keeps this buffer by reference. Refresh it at
                # delivery so movement before the click cannot count as effect.
                import numpy as np

                baseline = np.empty_like(baseline)

        index = 0

        def match(new: Any, old: Any) -> bool:
            nonlocal index
            # Delivery validates again after moving. Use order, not rectangle
            # equality: a caller may choose an effect overlapping the patch.
            slot = index
            index = (index + 1) % len(regions)
            if effect is not None and slot == len(regions) - 1 and mode != "strict":
                if rgb is not None and same_pixels(new[effect.height // 2, effect.width // 2], rgb):
                    raise FrameRefusal("already_matched")
                baseline[:] = new
                return True
            if same_pixels(new, old):
                return True
            if slot < patch_slot:
                reason = "control_changed"
            elif slot == patch_slot:
                reason = "item_patch_changed"
            else:
                reason = "effect_changed"
            detail = _metrics(slot, old, new, reason)
            detail["region"] = regions[slot].model_dump()
            if point_id is not None:
                detail["point_id"] = point_id
            if mode == "relaxed" and (not hover or slot == patch_slot):
                warnings = self.data.setdefault("warnings", [])
                if detail not in warnings:
                    warnings.append(detail)
                return True
            self.data.update(detail)
            return False

        observe = None if effect is None else lambda: self.target.crop(self.frame, effect)
        self.execute(point, regions, hover=hover, pixel_match=match, baseline=baseline,
                     ctrl=ctrl, shift=shift, alt=alt, button=button, observe=observe, condition=condition)

    def execute(self, point: Point, regions: tuple[Rectangle, ...], *,
                endpoint: Point | None = None, baseline: Any = None,
                observe: Callable[[], Any] | None = None,
                condition: dict[str, Any] | None = None,
                references: Mapping[Rectangle, Rectangle] | None = None,
                pixel_match: Callable[[Any, Any], bool] = same_pixels,
                before_copy: Callable[[], None] | None = None, hover: bool = False,
                ctrl: bool = False, button: Literal["left", "right", "middle"] = "left",
                shift: bool = False, alt: bool = False) -> None:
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
            args = {"button": button, "x": start[0], "y": start[1], "clicks": 1, "force": False}
        check = inputs.preflight(context, primitive, args, x=start[0], y=start[1],
                                 expected_hwnd=frame.window.hwnd, fail_on_mismatch=True,
                                 require_control_lease=True, control_lease_token=self.token)
        if isinstance(check, ToolResultEnvelope):
            raise FrameRefusal(check.error or "input_refused")
        if inputs.action_engine(context) is None:
            raise FrameRefusal("action_engine_unavailable")
        modifiers = tuple(key for key, active in (("ctrl", ctrl), ("shift", shift), ("alt", alt)) if active)
        for key in modifiers:
            if not context.check_policy("key_down", {"key": key}):
                raise FrameRefusal("policy_denied")
        prepared = inputs.validated_backend(context, primitive, None, keys=modifiers or keys,
                                             button=None if keys or hover else button)
        if isinstance(prepared, ToolResultEnvelope):
            raise FrameRefusal(prepared.error or "input_unavailable")
        name, backend = prepared
        chord: Callable[[], None] | None = None
        if modifiers:
            modified_click = getattr(backend, "modified_click", None)
            if callable(modified_click):
                chord = partial(modified_click, button, modifiers)
            elif button == "left" and modifiers == ("ctrl",):
                chord = getattr(backend, "ctrl_click", None)
            if not callable(chord):
                raise FrameRefusal("atomic_click_unavailable")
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
                    for key in modifiers:
                        held.key_down(key, name)
                    held.mouse_down(button, name)
                    try:
                        if chord is not None:
                            chord()
                        else:
                            backend.click(None, None, clicks=1, interval=0, button=button)
                    except ActionDeliveryError as exc:
                        # Downs, button pair, reversed ups: retain only unmatched
                        # downs in the inserted prefix for action-engine cleanup.
                        if exc.inserted != len(modifiers) + 1:
                            held.mouse_up(button, name)
                        for index, key in enumerate(modifiers):
                            if exc.inserted <= index or exc.inserted >= exc.requested - index:
                                held.key_up(key, name)
                        self.data["input_sent"] = exc.inserted > 0
                        raise
                    held.mouse_up(button, name)
                    for key in reversed(modifiers):
                        held.key_up(key, name)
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
