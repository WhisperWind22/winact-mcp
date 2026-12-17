"""Read a fresh clipboard revision bound to the window under the pointer."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
import time
from typing import Any

from winact_mcp.backends.clipboard import ClipboardUpdate, OwnerUnavailable
from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.scan_guard import ScanGuard
from winact_mcp.state.frames import FrameRefusal, Point

_CLIPBOARD_ERRORS = frozenset({
    "clipboard_busy", "clipboard_sequence_unavailable", "clipboard_sequence_changed",
    "clipboard_owner_unavailable", "clipboard_owner_mismatch", "clipboard_text_unavailable",
})


class OwnerRefusal(FrameRefusal):
    def __init__(self, reason: str) -> None:
        super().__init__("clipboard_owner_unavailable")
        self.reason = reason


def copy_at(op: CheckedAction, point: Point, guard: ScanGuard, *,
            allow_ownerless: bool = False,
            expected_hover: Any = None) -> tuple[ClipboardUpdate, Any]:
    with ExitStack() as stack:
        return _copy(op, point, guard, allow_ownerless, expected_hover, stack)


def _copy(op: CheckedAction, point: Point, guard: ScanGuard, allow_ownerless: bool,
          expected_hover: Any, stack: ExitStack) -> tuple[ClipboardUpdate, Any]:
    context, frame = op.context, op.frame
    if not context.check_policy("get_clipboard", {}) or not context.check_policy("mouse_move_relative", {}):
        raise FrameRefusal("policy_denied")
    start = frame.screen(point)
    clipboard = context.backends["clipboard"]
    sent_at: float
    hovered = expected_hover
    need_hover = allow_ownerless and guard.require_tooltip_match and guard.guard_mode != "off"
    read_fresh = (getattr(clipboard, "read_fresh_text", None)
                  if allow_ownerless and not guard.require_tooltip_match else None)

    changed: Callable[[], bool] | None = None

    def sequence() -> int | None:
        nonlocal changed
        try:
            return int(clipboard.sequence_number())
        except RuntimeError as exc:
            if (str(exc) != "clipboard_sequence_unavailable" or not allow_ownerless
                    or not hasattr(clipboard, "watch_updates")):
                raise FrameRefusal("clipboard_sequence_unavailable") from None
        try:
            changed = stack.enter_context(clipboard.watch_updates())
        except (RuntimeError, OSError, AttributeError):
            raise FrameRefusal("clipboard_sequence_unavailable") from None
        return None

    def before_copy() -> None:
        nonlocal sent_at, hovered
        op.frame = replace(frame, cursor=start)
        inputs.sleep(context, 0.12)
        pixels = guard.sample(point)
        if need_hover:
            hovered = frame.patch(*point).crop(pixels)
            if expected_hover is not None and not guard.stable(expected_hover, hovered):
                raise FrameRefusal("item_position_changed")
        # A revision supplied during pointer movement isn't the result of Ctrl+C.
        if previous is not None:
            current = sequence()
            if current is not None and current != previous:
                raise FrameRefusal("clipboard_sequence_changed")
        if changed is not None and changed():
            raise FrameRefusal("clipboard_sequence_changed")
        sent_at = time.monotonic()

    previous = sequence()
    guard.copy(point, before_copy, repeat=expected_hover is not None)
    deadline = time.monotonic() + op.timeout / 1000
    for _ in range(1 + (op.timeout + 24) // 25):
        guard.sample(point)
        try:
            fresh = time.monotonic() - sent_at <= 1.0
            update: ClipboardUpdate | None
            if changed is not None:
                if not fresh:
                    raise OwnerRefusal("freshness_expired")
                update = clipboard.read_notified_text(changed, frame.window.pid)
            elif fresh and read_fresh is not None:
                update = read_fresh(previous, frame.window.pid)
            else:
                update = clipboard.read_updated_text(
                    previous, frame.window.pid, allow_ownerless=allow_ownerless is True and fresh,
                )
        except RuntimeError as exc:
            code = str(exc)
            # A recoverable clipboard error must not hide focus or cursor loss.
            guard.sample(point)
            if isinstance(exc, OwnerUnavailable):
                expired = exc.reason == "null_owner" and allow_ownerless and not fresh
                raise OwnerRefusal("freshness_expired" if expired else exc.reason) from None
            raise FrameRefusal(code if code in _CLIPBOARD_ERRORS else "clipboard_read_failed") from None
        if update is not None:
            guard.sample(point)
            if not update.owner_verified and (allow_ownerless is not True or time.monotonic() - sent_at > 1.0):
                raise OwnerRefusal("freshness_expired" if allow_ownerless else "null_owner")
            return update, hovered
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        inputs.sleep(context, min(remaining, 0.025))
    raise FrameRefusal("clipboard_not_updated")
