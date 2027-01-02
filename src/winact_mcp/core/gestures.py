"""Single-attempt, frame-bound input without a required visual postcondition."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
import re
from string import ascii_lowercase, digits
from typing import Any

from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionBackendError, ActionDeliveryError, ActionPlan
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.operation_cancel import operation_cancelled
from winact_mcp.core.scan_vision import guard_metrics, guard_pixels_match
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle
from winact_mcp.state.input_state import OwnerScopedHeldInputRegistry


SUPPORTED_KEYS = frozenset({
    *ascii_lowercase, *digits, *(f"f{i}" for i in range(1, 13)),
    "esc", "enter", "tab", "space", "backspace", "delete", "up", "down", "left", "right",
    "home", "end", "pageup", "pagedown",
})
SUPPORTED_MODIFIERS = frozenset({"ctrl", "shift", "alt"})
DEFAULT_MODIFIER_DWELL_MS = 100
MAX_MODIFIER_DWELL_MS = 500


def validate_keypress(key: str, modifiers: Sequence[str]) -> None:
    """Also used before consuming the first action of a sequence."""
    if not key.isascii() or key.lower() not in SUPPORTED_KEYS:
        raise FrameRefusal("unsupported_key")
    _validate_modifiers(modifiers)


def _validate_modifiers(modifiers: Sequence[str]) -> None:
    if len(modifiers) > len(SUPPORTED_MODIFIERS) or any(m.lower() not in SUPPORTED_MODIFIERS for m in modifiers):
        raise FrameRefusal("unsupported_modifier")
    if len({m.lower() for m in modifiers}) != len(modifiers):
        raise FrameRefusal("duplicate_modifier")


def validate_text(text: str) -> None:
    if len(text) > 4096:
        raise FrameRefusal("text_too_large")
    if not text or re.search(r"[\x00\n-\r\x1c-\x1e\x85\u2028\u2029\ud800-\udfff]", text):
        raise FrameRefusal("invalid_text")


def _policy(op: CheckedAction, tool: str, **args: Any) -> None:
    if not op.context.check_policy(tool, args):
        raise FrameRefusal("policy_denied")


@dataclass(slots=True)
class _Delivery:
    op: CheckedAction
    backend: Any
    name: str
    held: OwnerScopedHeldInputRegistry
    cursor: Point
    points: tuple[Point, ...]
    counts: dict[str, int]

    def check(self, regions: tuple[Rectangle, ...] = (), mode: GuardMode = "off",
              guard: Rectangle | None = None, *, camera: bool = False) -> None:
        op = self.op
        index = 0

        def match(new: Any, old: Any) -> bool:
            nonlocal index
            slot = index
            index += 1
            box = regions[slot]
            compare = guard_pixels_match if camera and box != guard else same_pixels
            if compare(new, old):
                return True
            detail = guard_metrics(slot, old, new, "control_changed" if box == guard else "item_patch_changed")
            detail["region"] = box.model_dump()
            if mode == "relaxed":
                warnings = op.data.setdefault("warnings", [])
                if detail not in warnings:
                    warnings.append(detail)
                return True
            op.data.update(detail)
            return False

        op.target.validate(op.frame, regions, self.points, self.cursor, {}, pixel_match=match)
        inputs.lease(op.context).check_expiry()
        cancelled = operation_cancelled.get()
        if cancelled is not None and cancelled.is_set():
            raise FrameRefusal("cancelled")

    def wait(self, ms: int) -> None:
        # An early wheel notch, a key-down or a drag can legitimately change
        # the pixels. Never compare those changes to the original frame.
        for elapsed in range(0, ms, 50):
            inputs.sleep(self.op.context, min(ms - elapsed, 50) / 1000)
            self.check()

    def send_event(self, operation: Callable[[], None], requested: int = 1, *, stage: str,
                   undo_down: Callable[[], bool] | None = None) -> None:
        data = self.op.data
        already_sent = self.counts["inserted"]
        if not already_sent:
            data["input_sent"] = None
        try:
            inputs.deliver_counted(operation, requested=requested, aggregate=self.counts, stage=stage)
        except ActionDeliveryError as exc:
            if undo_down is not None and exc.inserted == already_sent:
                undo_down()
            data["input_sent"] = exc.inserted > 0
            raise
        except ActionBackendError as exc:
            if exc.inserted or already_sent:
                data["input_sent"] = True
            raise
        data["input_sent"] = True

    def press_key(self, key: str) -> None:
        self.held.key_down(key, self.name)
        self.send_event(partial(self.backend.key_down, key), stage="key",
                        undo_down=partial(self.held.key_up, key, self.name))

    def release_key(self, key: str) -> None:
        self.send_event(partial(self.backend.key_up, key), stage="key")
        self.held.key_up(key, self.name)

    def batch(self, keys: tuple[str, ...], send: Callable[[], None], *, wheel: bool = False) -> None:
        """Track a native prefix of downs, optional wheel, then reversed ups."""
        for key in keys:
            self.held.key_down(key, self.name)
        total = 2 * len(keys) + int(wheel)
        already_sent = self.counts["inserted"]
        try:
            self.send_event(send, total, stage="wheel" if wheel else "key")
        except ActionDeliveryError as exc:
            # Only the still-held prefix needs engine recovery. Never synthesize
            # releases for keys that the native batch did not actually press.
            inserted = exc.inserted - already_sent
            pending = min(inserted, max(0, total - inserted))
            for key in keys[pending:]:
                self.held.key_up(key, self.name)
            raise
        for key in reversed(keys):
            self.held.key_up(key, self.name)


def _execute(op: CheckedAction, tool: str, args: dict[str, Any], guard: Rectangle | None,
             mode: GuardMode, send: Callable[[_Delivery], None], *, points: tuple[Point, ...] = (),
             keys: tuple[str, ...] = (), modifiers: tuple[str, ...] = (), button: str | None = None,
             modifier_lead_ms: int = 0, modifier_tail_ms: int = 0, camera: bool = False) -> None:
    frame, context = op.frame, op.context
    screen = tuple(frame.screen(point) for point in points)
    regions: tuple[Rectangle, ...] = ()
    if guard is not None:
        guard.crop(frame.pixels)
        if mode != "off":
            regions = (guard,)
    if mode != "off":
        # A camera delta has no on-screen drop target. Still route-check both endpoints.
        regions += tuple(frame.patch(*point) for point in (points[:1] if camera else points))
    x, y = screen[0] if screen else (None, None)
    check = inputs.preflight(context, tool, args, x=x, y=y, expected_hwnd=frame.window.hwnd,
                             fail_on_mismatch=True, require_control_lease=True, control_lease_token=op.token,
                             frame=frame)
    if isinstance(check, ToolResultEnvelope):
        op.diagnose_target_refusal(check.error or "", "preflight", *screen)
        raise FrameRefusal(check.error or "input_refused")
    if inputs.action_engine(context) is None:
        raise FrameRefusal("action_engine_unavailable")
    for key in modifiers or keys:
        _policy(op, "key_down", key=key)
    prepared = inputs.validated_backend(context, tool, None, keys=modifiers or keys, button=button)
    if isinstance(prepared, ToolResultEnvelope):
        raise FrameRefusal(prepared.error or "input_unavailable")
    name, backend = prepared
    if tool == "scroll" and not callable(getattr(backend, "wheel_step", None)):
        raise FrameRefusal("wheel_unavailable")
    if name == "pyautogui" and (modifiers or tool in {"tap", "hotkey", "type_text"}):
        raise FrameRefusal("sendinput_required")
    if modifiers and not all(callable(getattr(backend, method, None)) for method in ("key_down", "key_up")):
        raise FrameRefusal("keyboard_unavailable")
    if args.get("method") == "unicode" and not getattr(backend, "unicode_available", True):
        raise FrameRefusal("unicode_unavailable")
    coordinates = tuple(CoordinateRequest("virtual_physical_px", *point) for point in screen)
    plan = ActionPlan(tool=tool, coordinates=coordinates[0] if coordinates else None,
                      additional_coordinates=coordinates[1:], expected_hwnd=frame.window.hwnd,
                      fail_on_mismatch=True, verification_enabled=False, max_retries=0, idempotent=False)
    refusal: str | None = None
    counts = {"requested": 0, "inserted": 0}
    hits = screen
    if not screen:
        # Keys go to the foreground window even when the mouse is elsewhere.
        # If the pointer is over that window, also detect a new covering popup.
        bounds = frame.window.bounds
        cx, cy = frame.cursor
        if (bounds.left <= cx < bounds.left + bounds.width
                and bounds.top <= cy < bounds.top + bounds.height):
            hits = (frame.cursor,)

    def deliver(_: Any, held: OwnerScopedHeldInputRegistry) -> None:
        nonlocal refusal
        delivery = _Delivery(op, backend, name, held, frame.cursor, hits, counts)
        try:
            delivery.check(regions, mode, guard, camera=camera)
            op.data["last_confirmed_step"] = "preflight"
            if screen and frame.cursor != screen[0]:
                backend.move_to(*screen[0], 0.0)
                op.data["pointer_moved"] = True
                delivery.cursor = screen[0]
                delivery.check(regions, mode, guard, camera=camera)
            if op.before_gesture:
                op.before_gesture()
                delivery.check()
            op.check_landmarks(delivery.cursor, hits)
            # As with a held modified click, recheck after pressing the chord and
            # before pressing the mouse; modifiers can change the target's UI.
            if modifiers:
                for index, key in enumerate(modifiers):
                    if index:
                        delivery.check()
                    delivery.press_key(key)
                    op.data["last_confirmed_step"] = "modifier_pressed"
                # Leave the full chord stable across application polling frames.
                delivery.wait(modifier_lead_ms)
                delivery.check(regions, mode, guard)
                op.check_landmarks(delivery.cursor, hits)
            send(delivery)
            if modifiers:
                delivery.wait(modifier_tail_ms)
                for key in reversed(modifiers):
                    delivery.release_key(key)
            op.data.update(input_sent=True, last_confirmed_step="input_sent")
            delivery.check()
        except FrameRefusal as exc:
            refusal = str(exc)
            op.record_target_change(exc, op.delivery_stage())
            raise

    result = inputs.execute_input_plan(context, plan, deliver_fn=deliver, backend_resolver=lambda _: backend)
    op.record_action_receipt(result, {**counts, "stage": tool} if counts["requested"] else None)
    if tool == "drag" and "drag" in op.data and result.cleanup.get("remaining_count") == 0:
        op.data["drag"]["released"] = True
    if result.status != "COMPLETED":
        native = result.evidence.get("failed_batch")
        error = refusal or (native["status"] if native is not None else result.status).lower()
        if refusal is None:
            op.diagnose_target_refusal(error, op.delivery_stage(), *hits)
        raise FrameRefusal(error)


def scroll(op: CheckedAction, point: Point, direction: str, steps: int, interval_ms: int,
           ctrl: bool, shift: bool, guard: Rectangle | None, guard_mode: GuardMode) -> None:
    if direction not in {"up", "down", "left", "right"} or not 1 <= steps <= 30 or not 0 <= interval_ms <= 1000:
        raise FrameRefusal("invalid_scroll")
    modifiers = tuple(key for key, enabled in (("ctrl", ctrl), ("shift", shift)) if enabled)
    x, y = op.frame.screen(point)

    def send(d: _Delivery) -> None:
        def notch() -> None:
            d.backend.wheel_step(direction, modifiers)

        for index in range(steps):
            if index:
                if interval_ms:
                    d.wait(interval_ms)
                else:
                    d.check()
            d.batch(modifiers, notch, wheel=True)
            op.data.update(steps_sent=index + 1, last_confirmed_step="wheel_step_sent")

    _execute(op, "scroll", {"x": x, "y": y, "clicks": steps, "direction": direction},
             guard, guard_mode, send, points=(point,), keys=modifiers)


def keypress(op: CheckedAction, key: str, modifiers: Sequence[str], duration_ms: int,
             guard: Rectangle | None, guard_mode: GuardMode) -> None:
    validate_keypress(key, modifiers)
    if not 0 <= duration_ms <= 5000:
        raise FrameRefusal("invalid_duration")
    keys = (*(m.lower() for m in modifiers), key.lower())

    def send(d: _Delivery) -> None:
        for index, name in enumerate(keys):
            if index:
                d.check()
            d.press_key(name)
        op.data["last_confirmed_step"] = "pressed"
        d.wait(duration_ms)
        for name in reversed(keys):
            d.release_key(name)

    if modifiers:
        _execute(op, "hotkey", {"keys": list(keys)}, guard, guard_mode, send, keys=keys)
    else:
        _execute(op, "tap", {"key": keys[0], "duration_ms": duration_ms}, guard, guard_mode, send, keys=keys)


def type_text(op: CheckedAction, text: str, method: str, clear_first: bool, guard: Rectangle | None,
              guard_mode: GuardMode, *, force: bool = False) -> None:
    validate_text(text)
    if method not in {"unicode", "clipboard"}:
        raise FrameRefusal("invalid_method")
    context = op.context
    if len(text) > int(context.config.get("max_type_text_chars", 4096)):
        raise FrameRefusal("text_too_large")
    keys: tuple[str, ...] = ("ctrl", "a") if clear_first else ()
    write_text: Callable[[str], None] | None = None
    if clear_first:
        _policy(op, "hotkey", keys=["ctrl", "a"])
    if method == "clipboard":
        if len(text) > int(context.config.get("max_clipboard_text_chars", 4096)):
            raise FrameRefusal("text_too_large")
        _policy(op, "set_clipboard", length=len(text), force=force)
        _policy(op, "hotkey", keys=["ctrl", "v"])
        keys += ("v",) if clear_first else ("ctrl", "v")
        adapter = context.backends.get("clipboard") or context.backends.get("clipboard_adapter")
        write_text = getattr(adapter, "set_text", None)
        if not callable(write_text):
            raise FrameRefusal("clipboard_write_unavailable")

    def send(d: _Delivery) -> None:
        if write_text is not None:
            write_text(text)
            op.data["clipboard_written"] = True
            d.check()
        if clear_first:
            d.batch(("ctrl", "a"), lambda: d.backend.hotkey("ctrl", "a"))
            op.data.update(input_sent=True, last_confirmed_step="selected")
            d.check()
        if method == "clipboard":
            d.batch(("ctrl", "v"), lambda: d.backend.hotkey("ctrl", "v"))
        else:
            # Win32 uses a down/up pair for every UTF-16 code unit.
            d.send_event(partial(d.backend.type_text, text), 2 * (len(text) + sum(ord(char) > 0xFFFF for char in text)),
                         stage="unicode")

    _execute(op, "type_text", {"text_length": len(text), "clear_first": clear_first, "method": method},
             guard, guard_mode, send, keys=keys)


def drag(op: CheckedAction, start: Point, end: Point, button: str, duration_ms: int,
         guard: Rectangle | None, guard_mode: GuardMode, *, modifiers: Sequence[str] = (),
         motion: str = "absolute", forward_ms: int = 0,
         modifier_lead_ms: int = DEFAULT_MODIFIER_DWELL_MS,
         modifier_tail_ms: int = DEFAULT_MODIFIER_DWELL_MS) -> None:
    if button not in {"left", "right", "middle"} or not 0 <= duration_ms <= 5000:
        raise FrameRefusal("invalid_drag")
    if not (0 <= modifier_lead_ms <= MAX_MODIFIER_DWELL_MS and 0 <= modifier_tail_ms <= MAX_MODIFIER_DWELL_MS):
        raise FrameRefusal("invalid_modifier_dwell")
    _validate_modifiers(modifiers)
    keys = tuple(key.lower() for key in modifiers)
    origin, dest = op.frame.screen(start), op.frame.screen(end)
    camera = motion == "camera"
    relative = camera or motion == "relative"
    if forward_ms and (not camera or forward_ms < 0 or duration_ms + forward_ms > 5000):
        raise FrameRefusal("invalid_camera_forward_duration")
    if camera:
        if (button != "right" or modifiers or start == end or guard_mode != "strict" or not guard
                or min(guard.width, guard.height) < 3 or guard.overlaps(op.frame.patch(*start))):
            raise FrameRefusal("camera_requires_right_drag_and_separate_strict_guard")
    elif motion not in ("absolute", "relative") or relative and (
        guard_mode != "strict" or not guard or min(guard.width, guard.height) < 3
        or not (guard.left <= start[0] < guard.left + guard.width
                and guard.top <= start[1] < guard.top + guard.height)
    ):
        raise FrameRefusal("relative_drag_requires_strict_start_guard")
    report: dict[str, Any] = {"motion": motion, "button": button, "sent_delta": [0, 0],
                              "moves_sent": 0, "released": None}
    op.data["drag"] = report

    def send(d: _Delivery) -> None:
        if relative and (d.name != "sendinput" or not callable(getattr(d.backend, "move_rel", None))):
            raise FrameRefusal("relative_drag_requires_sendinput")
        d.held.mouse_down(button, d.name)
        d.send_event(partial(d.backend.mouse_down, button=button), stage="drag_down",
                     undo_down=lambda: d.held.mouse_up(button, d.name))
        report["released"] = False
        op.data.update(input_sent=True, last_confirmed_step="pressed")
        previous = origin
        for x, y, delay in inputs._drag_steps(*origin, *dest, duration_ms / 1000, 0):
            if delay:
                inputs.sleep(op.context, delay)
            d.points = (d.cursor, (x, y), dest)
            d.check()
            if relative:
                dx, dy = x - previous[0], y - previous[1]
                if not dx and not dy:
                    continue
                d.send_event(partial(d.backend.move_rel, dx, dy, 0.0), stage="drag_move")
            else:
                d.send_event(partial(d.backend.move_to, x, y, 0.0), stage="drag_move")
            previous = (x, y)
            report.update(sent_delta=[x-origin[0], y-origin[1]], moves_sent=report["moves_sent"] + 1)
            # Relative counts are not physical pixels (acceleration, game cursor lock).
            d.cursor = op.target.cursor() if relative else previous
            if relative:
                op.frame.screen((d.cursor[0]-op.frame.region.left, d.cursor[1]-op.frame.region.top))
        d.points = (d.cursor,)
        d.check()
        if forward_ms:
            d.press_key("w")
            report["forward_ms"] = forward_ms
            d.wait(forward_ms)
            d.release_key("w")
            d.check()
        d.send_event(partial(d.backend.mouse_up, button=button), stage="drag_up")
        d.held.mouse_up(button, d.name)
        report["released"] = True
        op.data["last_confirmed_step"] = "input_sent"

    _execute(op, "drag", {"button": button, "start_x": origin[0], "start_y": origin[1],
                          "end_x": dest[0], "end_y": dest[1]},
             guard, guard_mode, send, points=(start, end), modifiers=keys, button=button,
             keys=("w",) if forward_ms else (),
             modifier_lead_ms=modifier_lead_ms, modifier_tail_ms=modifier_tail_ms, camera=camera)
