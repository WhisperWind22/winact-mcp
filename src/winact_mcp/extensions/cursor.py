"""Read-only cursor evidence, bound to the original observation or pending pickup."""

from __future__ import annotations

from typing import Any

from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.slot_vision import held_evidence, slot_match, tiled_slot_match
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle


def cursor_evidence(target: FrameTarget, frame: Frame, source: Rectangle | None,
                    empty_reference: Rectangle | None) -> dict[str, Any]:
    from winact_mcp.extensions.poe2 import matches_process

    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if frame.pending:
        if len(frame.pending.regions) != 5 or source is not None or empty_reference is not None:
            raise FrameRefusal("invalid_continuation")
        source, _, _, empty_reference, _ = frame.pending.regions
    if source is None or empty_reference is None:
        raise FrameRefusal("cursor_reference_required")
    if (source.overlaps(empty_reference) or source.width < empty_reference.width
            or source.height < empty_reference.height):
        raise FrameRefusal("invalid_footprints")
    item, empty = source.crop(frame.pixels), empty_reference.crop(frame.pixels)
    if tiled_slot_match(item, empty):
        raise FrameRefusal("source_empty")
    cursor = target.cursor()
    x, y = cursor[0] - frame.region.left, cursor[1] - frame.region.top
    frame.screen((x, y))
    target.check(frame, cursor)
    pixels = target.capture(frame.region)
    target.check(frame, cursor)
    if cursor != target.cursor():
        raise FrameRefusal("cursor_moved")
    data: dict[str, Any] = dict(holding_item=None, item_width=None, item_height=None,
                                placement_valid=None, confidence=0.0, cursor_position=[x, y], input_sent=False)
    left, top = x - source.width // 2, y - source.height // 2
    if left < 0 or top < 0 or left + source.width > frame.region.width or top + source.height > frame.region.height:
        return {**data, "uncertainty_reason": "probe_outside_frame"}
    slot = source.model_copy(update={"left": left, "top": top})
    if slot.overlaps(empty_reference):
        return {**data, "uncertainty_reason": "probe_overlaps_empty_reference"}
    if not slot_match(empty_reference.crop(pixels), empty):
        return {**data, "uncertainty_reason": "empty_reference_changed"}
    if tiled_slot_match(slot.crop(pixels), empty):
        data.update(holding_item=False, confidence=1.0)
        return data
    # A stationary inventory icon under the pointer is not a carried item.
    if slot.overlaps(source):
        return {**data, "uncertainty_reason": "probe_overlaps_source"}
    if not tiled_slot_match(source.crop(pixels), empty):
        reason = ("probe_changed_since_observation" if tiled_slot_match(slot.crop(frame.pixels), empty)
                  else "probe_empty_reference_mismatch")
        return {**data, "uncertainty_reason": reason}
    scale, confidence, tint = held_evidence(pixels, slot, item)
    if not scale:
        return {**data, "uncertainty_reason": "held_item_unverified"}
    data.update(holding_item=True, placement_valid=tint, confidence=confidence, held_scale=scale)
    try:
        grid, count = calibrate(frame.pixels)
    except FrameRefusal:
        return data
    width, height = source.width * count / grid.width, source.height * count / grid.height
    if (grid.left <= source.left < grid.left + grid.width and grid.top <= source.top < grid.top + grid.height
            and min(width, height) >= .8 and abs(width - round(width)) <= .2 and abs(height - round(height)) <= .2):
        data.update(item_width=round(width), item_height=round(height))
    return data
