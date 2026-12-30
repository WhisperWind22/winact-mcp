"""Shared identity predicates; callers own policy, freshness and visibility checks."""

from collections.abc import Callable
import time
from typing import Literal

from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.state.frames import Frame, Rectangle


def ordered_game_poses(first: Frame, second: Frame) -> bool:
    return (matches_process(first.window.process) and first.window == second.window and first.region == second.region
            and first.foreground_generation is not None and first.foreground_generation == second.foreground_generation
            and first.observation_order < second.observation_order)


def character_name_matches(op: CheckedAction, frame: Frame, label: Rectangle, expected: str, *,
                           expires: float, recheck: Callable[[], None] | None = None) -> bool:
    from winact_mcp.ocr.reading import normalize_text, read_crop

    # Use the configured name's script rather than spending the bounded OCR
    # budget on language guesses. Recheck the caller's authority after OCR.
    language: Literal["en", "ru"] = "ru" if any("\u0400" <= c <= "\u052f" for c in expected) else "en"
    result = read_crop(op.context, label.crop(frame.pixels), language=language,
                       deadline=min(expires, time.monotonic() + 1.0))
    if recheck is not None:
        recheck()
    return isinstance(result.value, str) and normalize_text(result.value) == normalize_text(expected)
