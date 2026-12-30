"""Single-attempt, frame-bound input without a required visual postcondition."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import re
from string import ascii_lowercase, digits
from typing import Any

from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionDeliveryError, ActionPlan, bounded_action_receipt
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.operation_cancel import operation_cancelled
from winact_mcp.core.scan_guard import _metrics
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle
from winact_mcp.state.input_state import OwnerScopedHeldInputRegistry


_KEYS = frozenset({
    *ascii_lowercase, *digits, *(f"f{i}" for i in range(1, 13)),
    "esc", "enter", "tab", "space", "backspace", "delete", "up", "down", "left", "right",
    "home", "end", "pageup", "pagedown",
})
_MODIFIERS = frozenset({"ctrl", "shift", "alt"})
DEFAULT_MODIFIER_DWELL_MS = 100
MAX_MODIFIER_DWELL_MS = 500


def validate_keypress(key: str, modifiers: Sequence[str]) -> None:
    """Also used before consuming the first action of a sequence."""
    if not key.isascii() or key.lower() not in _KEYS:
        raise FrameRefusal("unsupported_key")
    _validate_modifiers(modifiers)


def _validate_modifiers(modifiers: Sequence[str]) -> None:
    if len(modifiers) > len(_MODIFIERS) or any(m.lower() not in _MODIFIERS for m in modifiers):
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

    def check(self, regions: tuple[Rectangle, ...] = (), mode: GuardMode = "off",
              guard: Rectangle | None = None) -> None:
        op = self.op
        index = 0

        def match(new: Any, old: Any) -> bool:
            nonlocal index
            slot = index
            index += 1
            if same_pixels(new, old):
                return True
            box = regions[slot]
            detail = _metrics(slot, old, new, "control_changed" if box == guard else "item_patch_changed")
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

    def press_key(self, key: str) -> None:
        self.held.key_down(key, self.name)
        try:
            self.backend.key_down(key)
        except ActionDeliveryError as exc:
            if not exc.inserted:
                self.held.key_up(key, self.name)
            raise
        self.op.data["input_sent"] = True

    def release_key(self, key: str) -> None:
        self.backend.key_up(key)
        self.held.key_up(key, self.name)

    def batch(self, keys: tuple[str, ...], send: Callable[[], None], *, wheel: bool = False) -> None:
        """Track a native prefix of downs, optional wheel, then reversed ups."""
        for key in keys:
            self.held.key_down(key, self.name)
        total = 2 * len(keys) + int(wheel)
        try:
            send()
        except ActionDeliveryError as exc:
            # Only the still-held prefix needs engine recovery. Never synthesize
            # releases for keys that the native batch did not actually press.
            pending = min(exc.inserted, total - exc.inserted)
            for key in keys[pending:]:
                self.held.key_up(key, self.name)
            raise
        for key in reversed(keys):
            self.held.key_up(key, self.name)


def _execute(op: CheckedAction, tool: str, args: dict[str, Any], guard: Rectangle | None,
             mode: GuardMode, send: Callable[[_Delivery], None], *, points: tuple[Point, ...] = (),
             keys: tuple[str, ...] = (), modifiers: tuple[str, ...] = (), button: str | None = None,
             modifier_lead_ms: int = 0, modifier_tail_ms: int = 0) -> None:
    frame, context = op.frame, op.context
    screen = tuple(frame.screen(point) for point in points)
    regions: tuple[Rectangle, ...] = ()
    if guard is not None:
        guard.crop(frame.pixels)
        if mode != "off":
            regions = (guard,)
    if mode != "off":
        regions += tuple(frame.patch(*point) for point in points)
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
        delivery = _Delivery(op, backend, name, held, frame.cursor, hits)
        try:
            delivery.check(regions, mode, guard)
            op.data["last_confirmed_step"] = "preflight"
            if screen and frame.cursor != screen[0]:
                backend.move_to(*screen[0], 0.0)
                op.data["pointer_moved"] = True
                delivery.cursor = screen[0]
                delivery.check(regions, mode, guard)
            if op.before_gesture:
                op.before_gesture()
                delivery.check()
            op.data["input_sent"] = None
            # As with a held modified click, recheck after pressing the chord and
            # before pressing the mouse; modifiers can change the target's UI.
            if modifiers:
                for index, key in enumerate(modifiers):
                    if index:
                        delivery.check()
                    delivery.press_key(key)
                # Leave the full chord stable across application polling frames.
                delivery.wait(modifier_lead_ms)
                delivery.check(regions, mode, guard)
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
        except ActionDeliveryError as exc:
            op.data["input_sent"] = bool(op.data.get("input_sent") or exc.inserted)
            raise

    result = inputs.execute_input_plan(context, plan, deliver_fn=deliver, backend_resolver=lambda _: backend)
    op.data["action_receipt"] = bounded_action_receipt(result)
    if result.status != "COMPLETED":
        error = refusal or result.status.lower()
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
            op.data.update(input_sent=True, steps_sent=index + 1)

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
            d.backend.type_text(text)

    _execute(op, "type_text", {"text_length": len(text), "clear_first": clear_first, "method": method},
             guard, guard_mode, send, keys=keys)


def drag(op: CheckedAction, start: Point, end: Point, button: str, duration_ms: int,
         guard: Rectangle | None, guard_mode: GuardMode, *, modifiers: Sequence[str] = (),
         modifier_lead_ms: int = DEFAULT_MODIFIER_DWELL_MS,
         modifier_tail_ms: int = DEFAULT_MODIFIER_DWELL_MS) -> None:
    if button not in {"left", "right", "middle"} or not 0 <= duration_ms <= 5000:
        raise FrameRefusal("invalid_drag")
    if not (0 <= modifier_lead_ms <= MAX_MODIFIER_DWELL_MS and 0 <= modifier_tail_ms <= MAX_MODIFIER_DWELL_MS):
        raise FrameRefusal("invalid_modifier_dwell")
    _validate_modifiers(modifiers)
    keys = tuple(key.lower() for key in modifiers)
    origin, dest = op.frame.screen(start), op.frame.screen(end)

    def send(d: _Delivery) -> None:
        d.held.mouse_down(button, d.name)
        try:
            d.backend.mouse_down(button=button)
        except ActionDeliveryError as exc:
            if not exc.inserted:
                d.held.mouse_up(button, d.name)
            raise
        op.data.update(input_sent=True, last_confirmed_step="pressed")
        moves = inputs._drag_steps(*origin, *dest, duration_ms / 1000, 0)
        for x, y, delay in moves:
            if delay:
                inputs.sleep(op.context, delay)
            d.points = (d.cursor, (x, y), dest)
            d.check()
            d.backend.move_to(x, y, 0.0)
            d.cursor = (x, y)
        d.points = (dest,)
        d.check()
        d.backend.mouse_up(button=button)
        d.held.mouse_up(button, d.name)
        op.data["last_confirmed_step"] = "input_sent"

    _execute(op, "drag", {"button": button, "start_x": origin[0], "start_y": origin[1],
                          "end_x": dest[0], "end_y": dest[1]},
             guard, guard_mode, send, points=(start, end), modifiers=keys, button=button,
             modifier_lead_ms=modifier_lead_ms, modifier_tail_ms=modifier_tail_ms)
