"""Exact per-position empty evidence for an opt-in PoE2 transfer."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.input_service import lease
from winact_mcp.core.scan_vision import uncovered_parts
from winact_mcp.state.frames import Frame, FrameRefusal, FrameStore, PositionedBackground, Rectangle


class EmptyPositions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    frame_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    operator_confirmed_cursor_empty: StrictBool = Field(
        description="A human saw an empty cursor centred on the probe in the current action observation."
    )
    operator_confirmed_empty: StrictBool = Field(description=(
        "A human confirmed the source, destination, probe and its double-size clearance were empty and unoccluded "
        "in the earlier observation, and that the same panel and geometry remained open."
    ))


def check_visibility(op: CheckedAction, frame: Frame, regions: tuple[Rectangle, ...]) -> None:
    scopes = tuple(CaptureRegion(*frame.screen((r.left, r.top)), r.width, r.height) for r in regions)
    if reason := op.target.regions_unoccluded(frame, scopes):
        raise FrameRefusal(reason)


def _double_area(box: Rectangle) -> Rectangle:
    x, y = box.center
    if x < box.width or y < box.height:
        raise FrameRefusal("invalid_transfer_clearance")
    return Rectangle(left=x - box.width, top=y - box.height, width=2 * box.width, height=2 * box.height)


def load_background(op: CheckedAction, store: FrameStore, evidence: EmptyPositions,
                    source: Rectangle, destination: Rectangle, probe: Rectangle, reference: Rectangle,
                    controls: tuple[Rectangle, ...]) -> PositionedBackground:
    if not evidence.operator_confirmed_empty or not evidence.operator_confirmed_cursor_empty:
        raise FrameRefusal("transfer_operator_confirmation_required")
    manager = lease(op.context)
    generation = manager.active_generation(op.token)
    if generation is None:
        raise FrameRefusal("control_lease_required")
    frame = op.frame
    try:
        baseline = store.observation(evidence.frame_id, lease_generation=generation)
    except FrameRefusal as exc:
        if str(exc) == "cursor_calibration_frame_lease_mismatch":
            raise FrameRefusal("transfer_background_lease_mismatch") from exc
        raise
    if (baseline.window != frame.window or baseline.region != frame.region
            or frame.foreground_generation is None or baseline.foreground_generation != frame.foreground_generation
            or baseline.observation_order >= frame.observation_order):
        raise FrameRefusal("transfer_background_context_changed")
    clearance = _double_area(probe)
    source_area, destination_area = _double_area(source), _double_area(destination)
    areas = (source_area, destination_area, clearance)
    if (any(first.overlaps(second) for i, first in enumerate(areas) for second in areas[i+1:])
            or any(clearance.overlaps(r) for r in (reference, *controls))):
        raise FrameRefusal("invalid_transfer_clearance")
    edges = (*uncovered_parts(source_area, source), *uncovered_parts(destination_area, destination))
    if frame.cursor != frame.screen(probe.center):
        raise FrameRefusal("cursor_probe_center_required")
    # No parked sprite, tooltip, or cursor while recording the empty backgrounds.
    bx, by = baseline.cursor[0] - baseline.region.left, baseline.cursor[1] - baseline.region.top
    if any(r.left <= bx < r.left + r.width and r.top <= by < r.top + r.height
           for r in (*areas, reference, *controls)):
        raise FrameRefusal("transfer_background_pointer_over_evidence")
    for r in (reference, *controls):
        if not same_pixels(r.crop(frame.pixels), r.crop(baseline.pixels)):
            raise FrameRefusal("transfer_background_panel_changed")
    if not all(same_pixels(r.crop(frame.pixels), r.crop(baseline.pixels)) for r in edges):
        raise FrameRefusal("transfer_footprint_not_proved")
    check_visibility(op, frame, (*areas, reference, *controls))
    old_source = source.crop(baseline.pixels)
    old_destination = destination.crop(baseline.pixels)
    old_clearance = clearance.crop(baseline.pixels)
    if not same_pixels(destination.crop(frame.pixels), old_destination):
        raise FrameRefusal("destination_occupied")
    if not same_pixels(clearance.crop(frame.pixels), old_clearance):
        raise FrameRefusal("cursor_probe_occupied")
    # The baseline cannot be retroactively substituted, or reused after this attempt.
    store.consume(evidence.frame_id, continuation=False)
    return PositionedBackground(old_source.copy(), old_destination.copy(), old_clearance.copy(), clearance, edges)
