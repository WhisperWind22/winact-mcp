"""Game-independent visual evidence for transfers between equal-sized slots."""

from dataclasses import dataclass, replace
from itertools import combinations
import time
from typing import Any, Literal

import numpy as np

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

    def expected_pair(self, *, pickup: bool) -> Any:
        return np.hstack((self.empty, self.empty if pickup else self.item))

    def observe_pair(self, source: Any, destination: Any) -> tuple[dict[str, str], Any]:
        return {
            "source": self.classify(source),
            "destination": self.classify(destination),
        }, np.hstack((source, destination))


def transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place"],
             source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
             guard: Rectangle) -> None:
    frame = op.frame
    cells = (source, destination, empty_reference)
    regions = (*cells, guard)
    if (len({(r.width, r.height) for r in cells}) != 1
            or any(a.overlaps(b) for a, b in combinations(regions, 2))):
        raise FrameRefusal("invalid_footprints")
    item, target, empty = (r.crop(frame.pixels) for r in cells)
    if same_pixels(item, empty):
        raise FrameRefusal("source_empty")
    if not same_pixels(target, empty):
        raise FrameRefusal("destination_occupied")
    slots = SlotEvidence(item, empty)
    if frame.pending:
        if frame.pending.owner != op.token or frame.pending.regions != regions:
            raise FrameRefusal("invalid_continuation")
        op.data.update(operation_id=frame.pending.operation_id, last_confirmed_step="picked")
    op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                   expected="both_empty" if mode == "pick" else "item_at_destination")

    def sample() -> Any:
        # Both slots must belong to the same capture.
        pixels = op.target.capture(frame.region)
        if not same_pixels(guard.crop(pixels), guard.crop(frame.pixels)):
            raise FrameRefusal("guard_changed")
        op.data["observed"], pair = slots.observe_pair(source.crop(pixels), destination.crop(pixels))
        return pair

    op.execute(destination.center if mode == "place" else source.center,
               regions, endpoint=destination.center if mode == "drag" else None,
               references={source: empty_reference} if frame.pending else None,
               baseline=slots.expected_pair(pickup=mode == "pick"), observe=sample,
               condition={"kind": "unchanged", "epsilon": 0, "change_threshold": 0})
    if mode == "pick":
        pending = Continuation(op.token, op.data["operation_id"], regions)
        continuation = replace(frame, cursor=frame.screen(source.center), pending=pending,
                               expires=time.monotonic() + FRAME_TTL)
        op.data.update(last_confirmed_step="picked", continuation_id=store.issue(continuation))
    else:
        op.data["last_confirmed_step"] = "placed"
