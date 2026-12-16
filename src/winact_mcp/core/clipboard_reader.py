"""Read a fresh clipboard revision bound to the window under the pointer."""

from __future__ import annotations

import time
from typing import Any

from winact_mcp.backends.clipboard import ClipboardUpdate, OwnerUnavailable
from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle

_CLIPBOARD_ERRORS = frozenset({
    "clipboard_busy", "clipboard_sequence_unavailable", "clipboard_sequence_changed",
    "clipboard_owner_unavailable", "clipboard_owner_mismatch", "clipboard_text_unavailable",
})


class OwnerRefusal(FrameRefusal):
    def __init__(self, reason: str) -> None:
        super().__init__("clipboard_owner_unavailable")
        self.reason = reason


def copy_at(op: CheckedAction, point: Point, guard: Rectangle, *,
            allow_ownerless: bool = False,
            expected_hover: Any = None) -> tuple[ClipboardUpdate, Any]:
    context, target, frame = op.context, op.target, op.frame
    if not context.check_policy("get_clipboard", {}) or not context.check_policy("mouse_move_relative", {}):
        raise FrameRefusal("policy_denied")
    start = frame.screen(point)
    clipboard = context.backends["clipboard"]
    previous: int
    sent_at: float
    patch = frame.patch(*point)
    hovered = expected_hover

    def check_hover() -> None:
        if not same_pixels(target.crop(frame, guard), guard.crop(frame.pixels)):
            raise FrameRefusal("guard_changed")
        target.check(frame, start)
        if target.cursor() != start:
            raise FrameRefusal("cursor_moved")
        inputs.lease(context).check_expiry()
        frame.check_age()

    def before_copy() -> None:
        nonlocal previous, sent_at, hovered
        inputs.sleep(context, 0.12)
        if allow_ownerless:
            hovered = target.crop(frame, patch)
            if expected_hover is not None and not same_pixels(hovered, expected_hover):
                raise FrameRefusal("item_position_changed")
        check_hover()
        try:
            previous = clipboard.sequence_number()
            sent_at = time.monotonic()
        except RuntimeError:
            raise FrameRefusal("clipboard_sequence_unavailable") from None

    # The second observation must match the already highlighted item, not
    # the unhovered patch. Check it immediately before sending the hotkey.
    regions = (guard, patch) if expected_hover is None else (guard,)
    op.execute(point, regions, before_copy=before_copy)
    deadline = time.monotonic() + op.timeout / 1000
    for _ in range(1 + (op.timeout + 24) // 25):
        check_hover()
        try:
            fresh = time.monotonic() - sent_at <= 1.0
            update: ClipboardUpdate | None = clipboard.read_updated_text(
                previous, frame.window.pid, allow_ownerless=allow_ownerless is True and fresh,
            )
        except RuntimeError as exc:
            code = str(exc)
            # A recoverable clipboard error must not hide focus or cursor loss.
            check_hover()
            if isinstance(exc, OwnerUnavailable):
                expired = exc.reason == "null_owner" and allow_ownerless and not fresh
                raise OwnerRefusal("freshness_expired" if expired else exc.reason) from None
            raise FrameRefusal(code if code in _CLIPBOARD_ERRORS else "clipboard_read_failed") from None
        if update is not None:
            check_hover()
            if not update.owner_verified and (allow_ownerless is not True or time.monotonic() - sent_at > 1.0):
                raise OwnerRefusal("freshness_expired" if allow_ownerless else "null_owner")
            return update, hovered
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        inputs.sleep(context, min(remaining, 0.025))
    raise FrameRefusal("clipboard_not_updated")
