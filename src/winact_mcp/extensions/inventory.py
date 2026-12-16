"""Game-independent visual evidence for transfers between equal-sized slots."""

from dataclasses import dataclass, replace
from itertools import combinations
import time
from typing import Any, Literal

import numpy as np

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import FRAME_TTL, Continuation, FrameRefusal, FrameStore, Rectangle


@dataclass(frozen=True, eq=False)
class SlotEvidence:
    item: Any
    empty: Any

    def classify(self, crop: Any) -> str:
        if np.array_equal(crop, self.empty):
            return "empty"
        if np.array_equal(crop, self.item):
            return "item"
        return "unknown"

    def expected(self, *, pickup: bool, probe: bool) -> Any:
        crops = (self.empty, self.empty if pickup else self.item)
        if probe:
            return np.hstack((*crops, self.item if pickup else self.empty))
        return np.hstack(crops)


def transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place"],
             source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
             guard: Rectangle, cursor_probe: Rectangle | None = None) -> None:
    frame = op.frame
    pickup = mode == "pick"
    footprints = (source, destination) if cursor_probe is None else (source, destination, cursor_probe)
    cells = (*footprints, empty_reference)
    regions = (*cells, guard)
    if (len({(r.width, r.height) for r in cells}) != 1
            or any(a.overlaps(b) for a, b in combinations(regions, 2))):
        raise FrameRefusal("invalid_footprints")
    item, target, empty = (r.crop(frame.pixels) for r in (source, destination, empty_reference))
    if same_pixels(item, empty):
        raise FrameRefusal("source_empty")
    if not same_pixels(target, empty):
        raise FrameRefusal("destination_occupied")
    if cursor_probe is not None and not same_pixels(cursor_probe.crop(frame.pixels), empty):
        raise FrameRefusal("cursor_probe_occupied")
    slots = SlotEvidence(item, empty)
    if frame.pending:
        if frame.pending.owner != op.token or frame.pending.regions != regions:
            raise FrameRefusal("invalid_continuation")
        op.data.update(operation_id=frame.pending.operation_id, last_confirmed_step="picked")
    op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                   cursor_verified=False, expected="both_empty" if pickup else "item_at_destination")
    points = tuple(frame.screen(r.center) for r in footprints)
    op.target.check(frame, *points)
    fixed = guard.crop(frame.pixels)
    exact = {"kind": "unchanged", "epsilon": 0, "change_threshold": 0}

    def sample() -> Any:
        # All evidence must belong to the same capture, including the independent
        # empty reference. Never adopt a changed background as the new baseline.
        pixels = op.target.capture(frame.region)
        op.target.check(frame, *points)
        frame.check_age()
        inputs.lease(op.context).check_expiry()
        if not same_pixels(guard.crop(pixels), fixed):
            raise FrameRefusal("guard_changed")
        if not same_pixels(empty_reference.crop(pixels), empty):
            raise FrameRefusal("empty_reference_changed")
        return np.hstack(tuple(r.crop(pixels) for r in footprints))

    references = {source: empty_reference} if frame.pending else None
    if cursor_probe is not None:
        op.data.update(cursor_probe=cursor_probe.model_dump(), expected_cursor="item" if pickup else "empty")
        if frame.pending:
            # Recheck the held sprite on the probe, then prove it followed the
            # pointer to the still-empty destination before authorizing a click.
            approach = CheckedAction(op.context, op.target, frame, op.token, op.timeout, {})
            try:
                approach.execute(destination.center, regions, hover=True,
                                 references={source: empty_reference, cursor_probe: source},
                                 baseline=slots.expected(pickup=False, probe=True),
                                 observe=sample, condition=exact)
            finally:
                if approach.data.get("input_sent", False) is not False:
                    op.data["pointer_moved"] = True
                if "action_receipt" in approach.data:
                    op.data["approach_receipt"] = approach.data["action_receipt"]
            op.frame = replace(frame, cursor=frame.screen(destination.center))
            references = {source: empty_reference, destination: source}

    start = destination.center if mode == "place" else source.center
    endpoint = destination.center if mode == "drag" else None
    expected = slots.expected(pickup=pickup, probe=cursor_probe is not None)
    final = op
    if cursor_probe is not None:
        # The sprite can obscure either slot. Move off the slots before deciding
        # the effect; preserve the original delivery receipt even if hover fails.
        op.execute(start, regions, endpoint=endpoint, references=references)
        at_endpoint = replace(frame, cursor=frame.screen(endpoint or start))
        final = CheckedAction(op.context, op.target, at_endpoint, op.token, op.timeout, {})

    try:
        if cursor_probe is None:
            op.execute(start, regions, endpoint=endpoint, references=references,
                       baseline=expected, observe=sample, condition=exact)
        else:
            final.execute(cursor_probe.center, (guard, empty_reference, cursor_probe),
                          hover=True, baseline=expected, observe=sample, condition=exact)
    finally:
        op.last = final.last
        if final is not op and "action_receipt" in final.data:
            op.data["cursor_receipt"] = final.data["action_receipt"]
        if "observation" in final.data:
            op.data["observation"] = final.data["observation"]
        if op.last is not None:
            crops = np.hsplit(op.last, len(footprints))
            op.data["observed"] = {
                "source": slots.classify(crops[0]), "destination": slots.classify(crops[1]),
                "cursor": slots.classify(crops[2]) if cursor_probe else "unknown",
            }

    position = cursor_probe.center if cursor_probe else endpoint or start
    op.data.update(effect_verified=True, cursor_position=list(position))
    if cursor_probe is not None:
        op.data.update(cursor_verified=True, cursor_state=op.data["observed"]["cursor"])
    if pickup:
        pending = Continuation(op.token, op.data["operation_id"], regions)
        continuation = replace(frame, cursor=frame.screen(position), pending=pending,
                               expires=time.monotonic() + FRAME_TTL)
        op.data.update(last_confirmed_step="picked", continuation_id=store.issue(continuation))
    else:
        op.data["last_confirmed_step"] = "placed"
