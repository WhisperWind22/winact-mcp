"""Verify one pan by finding two original landmarks in the same new capture."""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations
import time
from typing import Any

from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import FRAME_TTL, FrameRefusal, FrameStore, Point, Rectangle


_RGB_TOLERANCE = 3
_MAX_CANDIDATES = 256


class _Landmark:
    def __init__(self, box: Rectangle, pixels: Any) -> None:
        import numpy as np

        if not (3 <= box.width <= 128 and 3 <= box.height <= 128):
            raise FrameRefusal("invalid_landmarks")
        self.box = box
        self.rgb = box.crop(pixels)
        self.channel = int(np.ptp(self.rgb, axis=(0, 1)).argmax())
        plane = self.rgb[:, :, self.channel]
        # Neither a uniform tile nor one anomalous pixel identifies a feature.
        ordered = np.partition(plane, (1, plane.size - 2), axis=None)
        if int(ordered[-2]) - int(ordered[1]) < 24:
            raise FrameRefusal("indistinct_landmark")
        self.probes = (
            divmod(int(plane.argmax()), box.width), divmod(int(plane.argmin()), box.width),
            (box.height // 2, box.width // 2), (0, 0), (box.height - 1, box.width - 1),
        )
        # The original must already have exactly one possible location.
        self.locate(pixels)

    def locate(self, pixels: Any) -> Rectangle | None:
        import numpy as np

        # Search the entire observed region, not just near the drag vector. Each
        # probe is a necessary condition for a full RGB match, never a score.
        h, w = self.box.height, self.box.width
        rows, cols = pixels.shape[0] - h + 1, pixels.shape[1] - w + 1
        possible = None
        for y, x in self.probes:
            value = int(self.rgb[y, x, self.channel])
            plane = pixels[y:y + rows, x:x + cols, self.channel]
            close = ((plane >= max(0, value - _RGB_TOLERANCE))
                     & (plane <= min(255, value + _RGB_TOLERANCE)))
            if possible is None:
                possible = close
            else:
                possible &= close
            if np.count_nonzero(possible) <= _MAX_CANDIDATES:
                break
        else:
            # Never truncate a repetitive search and call the first hit unique.
            raise FrameRefusal("ambiguous_landmark")

        match = None
        for top, left in zip(*np.nonzero(possible)):
            crop = pixels[top:top + h, left:left + w]
            if np.abs(np.subtract(crop, self.rgb, dtype=np.int16)).max() > _RGB_TOLERANCE:
                continue
            if match is not None:
                raise FrameRefusal("ambiguous_landmark")
            match = Rectangle(left=int(left), top=int(top), width=w, height=h)
        return match


def pan(op: CheckedAction, store: FrameStore, start: Point, end: Point,
        guard: Rectangle, landmarks: list[Rectangle]) -> None:
    frame = op.frame
    if start == end:
        raise FrameRefusal("invalid_drag")
    if len(landmarks) != 2 or any(a.overlaps(b) for a, b in combinations((*landmarks, guard), 2)):
        raise FrameRefusal("invalid_landmarks")
    regions = (guard, *landmarks, frame.patch(*start), frame.patch(*end))
    fixed = guard.crop(frame.pixels)
    first, second = (_Landmark(box, frame.pixels) for box in landmarks)
    matched: tuple[int, int, Any] | None = None

    def observe() -> Any:
        nonlocal matched
        pixels = op.target.capture(frame.region)
        if not same_pixels(fixed, guard.crop(pixels)):
            raise FrameRefusal("guard_changed")
        a, b = first.locate(pixels), second.locate(pixels)
        if a is None or b is None or a.overlaps(guard) or b.overlaps(guard):
            return None
        dx, dy = a.left - first.box.left, a.top - first.box.top
        if (dx, dy) == (0, 0) or (dx, dy) != (b.left - second.box.left, b.top - second.box.top):
            return None
        matched = dx, dy, pixels
        return a.crop(pixels)

    try:
        op.execute(start, regions, endpoint=end, baseline=first.rgb, observe=observe,
                   condition={"kind": "unchanged", "epsilon": _RGB_TOLERANCE, "change_threshold": 0})
    finally:
        # A sample is not a new observation until the engine's final checks pass.
        op.last = None
    assert matched is not None
    dx, dy, pixels = matched
    fresh = replace(frame, pixels=pixels, cursor=frame.screen(end), expires=time.monotonic() + FRAME_TTL)
    op.data.update(dx=dx, dy=dy, frame_id=store.issue(fresh), expires_in_ms=FRAME_TTL * 1000)
    op.last = pixels
