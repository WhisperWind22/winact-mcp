"""Read a fresh clipboard revision bound to the window under the pointer."""

from __future__ import annotations

import time

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle

_CLIPBOARD_ERRORS = frozenset({
    "clipboard_busy", "clipboard_sequence_unavailable", "clipboard_sequence_changed",
    "clipboard_owner_unavailable", "clipboard_owner_mismatch", "clipboard_text_unavailable",
})


def copy_at(op: CheckedAction, point: Point, guard: Rectangle) -> str:
    context, target, frame = op.context, op.target, op.frame
    if not context.check_policy("get_clipboard", {}) or not context.check_policy("mouse_move_relative", {}):
        raise FrameRefusal("policy_denied")
    start = frame.screen(point)
    clipboard = context.backends["clipboard"]
    previous: int

    def check_hover() -> None:
        if not same_pixels(target.crop(frame, guard), guard.crop(frame.pixels)):
            raise FrameRefusal("guard_changed")
        target.check(frame, start)
        if target.cursor() != start:
            raise FrameRefusal("cursor_moved")
        inputs.lease(context).check_expiry()
        frame.check_age()

    def before_copy() -> None:
        nonlocal previous
        inputs.sleep(context, 0.12)
        check_hover()
        try:
            previous = clipboard.sequence_number()
        except RuntimeError:
            raise FrameRefusal("clipboard_sequence_unavailable") from None

    op.execute(point, (guard, frame.patch(*point)), before_copy=before_copy)
    deadline = time.monotonic() + op.timeout / 1000
    for _ in range(1 + (op.timeout + 24) // 25):
        target.check(frame, start)
        try:
            text = clipboard.read_updated_text(previous, frame.window.pid)
        except RuntimeError as exc:
            code = str(exc)
            if code == "clipboard_owner_unavailable":
                # A visual fallback is possible only while the original hover is valid.
                check_hover()
            raise FrameRefusal(code if code in _CLIPBOARD_ERRORS else "clipboard_read_failed") from None
        check_hover()
        if text is not None:
            return text
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        inputs.sleep(context, min(remaining, 0.025))
    raise FrameRefusal("clipboard_not_updated")
