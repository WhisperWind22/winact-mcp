"""Non-replayable actions on validated frames. Never put pixels or copied text in receipts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
import time
from typing import Any, Literal

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import (
    ActionDeliveryError, ActionPlan, ActionResult, ActionTargetMismatchError, CaptureObservation, bounded_action_receipt,
)
from winact_mcp.core.display_topology import CoordinateRequest, DisplayTopologyUnavailable
from winact_mcp.core.frame_target import ForegroundChanged, FrameTarget, GuardChanged, TargetChanged, same_pixels
from winact_mcp.core.operation_cancel import check_cancelled
from winact_mcp.core.scan_vision import guard_metrics
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.state.input_state import OwnerScopedHeldInputRegistry
from winact_mcp.tools.context import ToolContext


GuardMode = Literal["strict", "relaxed", "off"]
TargetStage = Literal["preflight", "during_input", "post_input", "result_frame"]


class CheckedAction:
    def __init__(self, context: ToolContext, target: FrameTarget, frame: Frame,
                 token: str, timeout: int, data: dict[str, Any]) -> None:
        self.context = context
        self.target = target
        self.frame = frame
        self._observed = frame
        self.token = token
        self.timeout = timeout
        self.data = data
        self.last: Any = None
        self.guard_thumbnail: tuple[Any, dict[str, Any], dict[str, Any]] | None = None
        self.before_gesture: Callable[[], None] | None = None

    def check_frame_state(self) -> None:
        mode = self.data.get("guard_mode", "strict")

        def warn(detail: dict[str, Any]) -> None:
            self.data.setdefault("warnings", []).append(detail)

        self.target.check_state(self.frame, pixel_guards=mode != "off",
                                warn_automatic=warn if mode == "relaxed" else None)

    def check_landmarks(self, cursor: Point, points: tuple[Point, ...]) -> None:
        # A step's "when" may refresh its pixels. Explicit panel landmarks
        # still belong to the original observation, even after pointer motion.
        if self._observed.required_guard_count:
            self.target.check_state(self._observed, pixel_guards=False, cursor=cursor, points=points)
            inputs.lease(self.context).check_expiry()
            check_cancelled()

    def record_target_change(self, exc: FrameRefusal, stage: TargetStage) -> None:
        if isinstance(exc, ForegroundChanged):
            self.data["frame_invalid_reason"] = "foreground_changed"
        elif isinstance(exc, GuardChanged) and "guard_check" not in self.data:
            detail = {"stage": stage, **exc.detail}
            if detail["source"] == "delivery_guard":
                detail["source"] = {
                    "control_changed": "action_guard",
                    "item_patch_changed": "action_point_patch",
                    "effect_changed": "effect_baseline",
                }.get(self.data.get("suspected_reason", ""), detail["source"])
            if exc.thumbnail_metadata is not None and self.context.check_policy("screenshot", {}):
                self.guard_thumbnail = (exc.thumbnail, detail, exc.thumbnail_metadata)
            self.data["guard_check"] = detail
        elif isinstance(exc, TargetChanged):
            self.data.setdefault("target_transition", {"stage": stage, **exc.detail})
            if exc.detail["focus_lost"] or exc.detail["process_changed"]:
                manager = inputs.lease(self.context)
                if manager.target() is not None:
                    manager.invalidate_frames()

    def guard_image(self) -> Any:
        if self.guard_thumbnail is None:
            return None
        pixels, detail, metadata = self.guard_thumbnail
        detail["diff_thumbnail"] = metadata
        return pixels

    def delivery_stage(self) -> TargetStage:
        if self.data.get("input_sent") is False:
            return "preflight"
        if self.data.get("last_confirmed_step") in {"input_sent", "verified", "state_confirmed", "copy_sent", "hovered"}:
            return "post_input"
        return "during_input"

    def record_action_receipt(self, result: ActionResult, progress: dict[str, Any] | None = None) -> None:
        receipt = bounded_action_receipt(result)
        if "delivery" not in receipt and progress is not None:
            receipt["delivery"] = progress
        self.data["action_receipt"] = receipt
        confirmed = receipt.get("delivery", {}).get("inserted")
        self.data["confirmed_input_events"] = confirmed if confirmed is not None else (
            0 if self.data.get("input_sent") is False else None
        )

    def diagnose_target_refusal(self, code: str, stage: TargetStage, *points: Point) -> None:
        # The engine may reject before invoking our delivery or next observation.
        # This follow-up sample supplements the refusal; it cannot override it.
        if code not in {"target_mismatch", "topology_changed"} or "target_transition" in self.data:
            return
        try:
            self.target.check(self.frame, *points)
        except FrameRefusal as exc:
            self.record_target_change(exc, stage)
        except DisplayTopologyUnavailable:
            pass

    def verify_transition(self, *, hwnd: int, pid: int, region: Rectangle,
                          matches: Callable[[Any], bool], points: tuple[Point, ...] = ()) -> None:
        """Evaluate an explicit destination-state predicate on fresh private pixels.

        Only trusted internal predicates belong here. A matched state neither
        proves causation nor validates the old frame or changes the input receipt.
        Caller must hold the lease operation lock, as with other checked actions.
        """
        result: dict[str, Any] = {"status": "unknown"}
        self.data["transition_verification"] = result
        if (self.data.get("input_sent") is not True
                or self.data.get("last_confirmed_step") not in {"pressed", "input_sent", "verified"}):
            result["reason"] = "input_not_confirmed"
            return
        lease = inputs.lease(self.context)
        if not lease.validate(token=self.token)["ok"]:
            result["reason"] = "control_lease_required"
            return
        if not self.context.check_policy("observe", {}) or not self.context.check_policy("screenshot", {}):
            result["reason"] = "policy_denied"
            return
        try:
            pixels = self.target.transition_pixels(self.frame.window, hwnd, pid, region, points)
            matched = matches(pixels)
            lease.check_expiry()
        except FrameRefusal as exc:
            result["reason"] = str(exc)
        except ActionTargetMismatchError:
            result["reason"] = "target_mismatch"
        except DisplayTopologyUnavailable:
            result["reason"] = "display_topology_unavailable"
        except ControlLeaseExpiredError:
            result["reason"] = "control_lease_expired"
        else:
            result.update(status="verified" if matched else "mismatch", hwnd=hwnd)

    def result_frame(self, scope: CaptureRegion, settle_ms: int, regions: tuple[Rectangle, ...], *,
                     check_evidence: Callable[[], None] | None = None) -> Frame:
        """Observe after delivery; do not reinterpret a capture as proof of an effect."""
        lease = inputs.lease(self.context)
        frame = self.frame
        cursor = self.target.cursor()

        def wait(ms: int) -> None:
            for offset in range(0, ms, 50):
                lease.check_expiry()
                self.target.check(frame)
                if self.target.cursor() != cursor:
                    raise FrameRefusal("cursor_moved")
                inputs.sleep(self.context, min(50, ms - offset) / 1000)

        def capture() -> Frame:
            lease.check_expiry()
            if check_evidence is not None:
                check_evidence()
            fresh = self.target.refresh(frame, scope, cursor)
            if check_evidence is not None:
                check_evidence()
            lease.check_expiry()
            return fresh

        try:
            wait(settle_ms)
            fresh = capture()
            if not settle_ms or not regions:
                return fresh
            # Confirm named panels have settled, not the potentially animated game world.
            for _ in range(4):
                wait(50)
                current = capture()
                if all(same_pixels(r.crop(fresh.pixels), r.crop(current.pixels)) for r in regions):
                    return current
                fresh = current
            raise FrameRefusal("result_not_stable")
        except TargetChanged as exc:
            self.record_target_change(exc, "result_frame")
            raise

    def record_effect_geometry(self, region: CaptureRegion) -> None:
        frame, window = self.frame.region, self.frame.window.bounds

        def relative_to(origin: CaptureRegion) -> dict[str, int]:
            return {"left": region.left - origin.left, "top": region.top - origin.top,
                    "width": region.width, "height": region.height}

        self.data["effect_coordinates"] = {
            "frame": relative_to(frame), "window": relative_to(window), "screen": region.as_monitor(),
        }
        self._warn_point_only_effect()

    def record_point_geometry(self, point: Point, *, endpoint: Point | None = None) -> None:
        frame = self.frame
        window = frame.window.bounds

        def describe(native: Point) -> dict[str, Any]:
            x, y = frame.screen(native)
            return {"frame": list(native), "window": [x - window.left, y - window.top], "screen": [x, y]}

        self.data["action_point"] = describe(point)
        if endpoint is not None:
            self.data["action_endpoint"] = describe(endpoint)
        self._warn_point_only_effect()

    def _warn_point_only_effect(self) -> None:
        area = self.data.get("effect_coordinates", {}).get("screen")
        if area is None or (area["width"], area["height"]) != (1, 1):
            return
        location = [area["left"], area["top"]]
        if any(self.data.get(key, {}).get("screen") == location for key in ("action_point", "action_endpoint")):
            self.data["effect_scope_warning"] = {
                "reason": "action_point_only",
                "guidance": "An action-point pixel does not verify the destination state. "
                            "Use an independent effect area (effect_space=window) or observe the destination "
                            "before deciding whether any further input is safe.",
            }

    def point_input(self, point: Point, guard: Rectangle | None, mode: GuardMode, *,
                    effect: Rectangle | None = None, rgb: tuple[int, int, int] | None = None,
                    point_id: str | None = None, ctrl: bool = False,
                    button: Literal["left", "right", "middle"] = "left",
                    shift: bool = False, alt: bool = False, click: bool = False,
                    duration_ms: int = 0, before_press: Callable[[], None] | None = None) -> None:
        """Pixel policy for explicit clicks and hover scans only, never transfers."""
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
            self.record_effect_geometry(CaptureRegion(*self.frame.screen((effect.left, effect.top)),
                                                      effect.width, effect.height))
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
            detail = guard_metrics(slot, old, new, reason)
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
                     ctrl=ctrl, shift=shift, alt=alt, button=button, observe=observe, condition=condition,
                     duration_ms=duration_ms, before_press=before_press)

    def execute(self, point: Point, regions: tuple[Rectangle, ...], *,
                endpoint: Point | None = None, baseline: Any = None,
                observe: Callable[[], Any] | None = None,
                condition: dict[str, Any] | None = None,
                references: Mapping[Rectangle, Rectangle] | None = None,
                pixel_match: Callable[[Any, Any], bool] = same_pixels,
                before_copy: Callable[[], None] | None = None, hover: bool = False,
                ctrl: bool = False, button: Literal["left", "right", "middle"] = "left",
                shift: bool = False, alt: bool = False, duration_ms: int = 0,
                before_press: Callable[[], None] | None = None,
                witnessed_hover: bool = False, before_delivery: Callable[[], None] | None = None) -> None:
        if not 0 <= duration_ms <= 5000:
            raise FrameRefusal("invalid_duration")
        context, frame = self.context, self.frame
        start = frame.screen(point)
        end = frame.screen(endpoint) if endpoint else None
        points = (start, end) if end else (start,)
        for region in regions:
            region.crop(frame.pixels)
        if not (hover or before_copy):
            self.record_point_geometry(point, endpoint=endpoint)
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
                                 require_control_lease=True, control_lease_token=self.token, frame=frame)
        if isinstance(check, ToolResultEnvelope):
            self.diagnose_target_refusal(check.error or "", "preflight", *points)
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
        witnessed_move = getattr(backend, "move_to_witnessed", None) if witnessed_hover else None
        if witnessed_hover and (not hover or not callable(witnessed_move)):
            raise FrameRefusal("inventory_input_continuity_unavailable")
        chord: Callable[[], None] | None = None
        if duration_ms and name == "pyautogui":
            raise FrameRefusal("sendinput_required")
        if modifiers and not duration_ms:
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
        counts = {"requested": 0, "inserted": 0}

        lease = inputs.lease(context)
        reference_regions = references or {}

        def validate(cursor: Point, checks: tuple[Rectangle, ...] = regions) -> None:
            self.target.validate(frame, checks, points, cursor, reference_regions, pixel_match=pixel_match)
            lease.check_expiry()
            if (duration_ms or before_press is not None) and not lease.validate(token=self.token)["ok"]:
                raise FrameRefusal("control_lease_required")

        def prepare_press() -> None:
            if before_press is not None:
                before_press()
                # Capture can take long enough to lose focus or the lease.
                validate(start, ())
            self.check_landmarks(start, points)
            if before_delivery is not None:
                before_delivery()
            check_cancelled()

        def prepare_drag() -> None:
            validate(start)
            self.check_landmarks(start, points)

        def timed_click(held: OwnerScopedHeldInputRegistry) -> dict[str, Any]:
            def send(event: Callable[[], None], undo_down: Callable[[], bool] | None = None) -> None:
                if not counts["requested"]:
                    self.data["input_sent"] = None
                try:
                    inputs.deliver_counted(event, requested=1, aggregate=counts, stage="click")
                except ActionDeliveryError as exc:
                    # An uninserted down needs no synthetic up. Leave uncertain
                    # downs and failed releases registered for engine cleanup.
                    if undo_down is not None and exc.inserted == counts["inserted"]:
                        undo_down()
                    self.data["input_sent"] = exc.inserted > 0
                    raise
                self.data["input_sent"] = True

            for index, key in enumerate(modifiers):
                check_cancelled()
                held.key_down(key, name)
                send(partial(backend.key_down, key), partial(held.key_up, key, name))
                validate(start, regions if index == len(modifiers) - 1 else ())

            prepare_press()
            held.mouse_down(button, name)
            send(partial(backend.mouse_down, button=button), partial(held.mouse_up, button, name))
            self.data["last_confirmed_step"] = "pressed"
            # A press may legitimately change pixels. Continue checking the
            # target, cursor and lease without replacing the effect baseline.
            # Include time spent checking the window in the hold budget.
            remaining = duration_ms / 1000
            deadline = time.monotonic() + remaining
            for elapsed in range(0, duration_ms, 50):
                inputs.sleep(context, min(remaining, 0.05, (duration_ms - elapsed) / 1000))
                validate(start, ())
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
            send(partial(backend.mouse_up, button=button))
            held.mouse_up(button, name)
            for key in reversed(modifiers):
                send(partial(backend.key_up, key))
                held.key_up(key, name)
            self.data["last_confirmed_step"] = "input_sent"
            validate(start, ())
            return {"delivery": {**counts, "stage": "click"}}

        def deliver(_: Any, held: OwnerScopedHeldInputRegistry) -> dict[str, Any] | None:
            nonlocal refusal
            receipt = None
            try:
                validate(frame.cursor)
                self.data["last_confirmed_step"] = "preflight" if not frame.pending else "picked"
                if hover:
                    self.data["input_sent"] = None
                    if witnessed_move is None:
                        backend.move_to(*start, 0.0)
                    else:
                        witnessed_move(*start)
                    self.data.update(input_sent=True, last_confirmed_step="hovered")
                    return None
                if before_copy:
                    self.data["input_sent"] = None
                    backend.move_to(*start, 0.0)
                    self.data.update(input_sent=True, last_confirmed_step="hovered")
                    before_copy()
                    validate(start, ())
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
                        before_press=prepare_drag,
                    )
                else:
                    # Moving the pointer can itself open a menu or replace the target.
                    if frame.cursor != start:
                        backend.move_to(*start, 0.0)
                        self.data["pointer_moved"] = True
                        validate(start)
                    if duration_ms:
                        return timed_click(held)
                    prepare_press()
                    self.data["input_sent"] = None
                    for key in modifiers:
                        held.key_down(key, name)
                    held.mouse_down(button, name)
                    try:
                        event = chord or partial(backend.click, None, None, clicks=1, interval=0, button=button)
                        if name == "sendinput":
                            inputs.deliver_counted(event, requested=2 * (len(modifiers) + 1),
                                                   aggregate=counts, stage="click")
                        else:
                            event()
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
                self.record_target_change(exc, self.delivery_stage())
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
                self.record_target_change(exc, "post_input")
                raise

        result = inputs.execute_input_plan(
            context, plan, deliver_fn=deliver,
            before_fn=lambda: CaptureObservation(value=baseline, evidence={}),
            after_fn=after, backend_resolver=lambda _: backend,
        )
        self.record_action_receipt(result, {**counts, "stage": "click"} if counts["requested"] else None)
        if "observation" in result.evidence:
            self.data["observation"] = result.evidence["observation"]
        if result.status != "COMPLETED":
            error = refusal or result.status.lower()
            if refusal is None:
                stage = self.delivery_stage()
                self.diagnose_target_refusal(error, stage, *(points if stage == "preflight" else ()))
            raise FrameRefusal(error)
        if observe is not None:
            self.data.update(effect_verified=True, last_confirmed_step="verified")
