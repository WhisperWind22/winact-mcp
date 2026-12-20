"""Live evidence and checked single-attempt input for one PoE 2 tool call."""

from collections.abc import Callable, Iterable
from dataclasses import replace
from hashlib import sha256
import time
from typing import Any

import numpy as np

from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.extensions.poe2_readings import TITLES, clean, parse_cell
from winact_mcp.extensions.poe2_snapshot_models import Cell, Language, Scrollbar, StateSamples
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle


class Session:
    def __init__(self, op: CheckedAction, guard: Rectangle, language: Language, settle_ms: int) -> None:
        self.op = op
        self.guard = guard
        self.language = language
        self.settle = settle_ms / 1000
        self.baseline = op.frame.pixels
        self.proof = guard.crop(self.baseline)
        self.samples: dict[Rectangle, Any] = {}
        self.thumbs: dict[Rectangle, Any] = {}
        self.minimum_budget = 0
        self.memo: dict[tuple[tuple[int, ...], bytes], str | None] = {}
        self.capture()

    @property
    def data(self) -> dict[str, Any]:
        return self.op.data

    @property
    def pixels(self) -> Any:
        return self.op.frame.pixels

    def require_budget(self, ms: int) -> None:
        lease = inputs.lease(self.op.context)
        lease.check_expiry()
        self.op.frame.check_age()
        if min(lease.remaining_ms(), (self.op.frame.expires - time.monotonic()) * 1000) < ms:
            raise FrameRefusal("insufficient_control_budget")

    def bound(self, region: Rectangle) -> Any:
        return region.crop(self.baseline)

    def check(self, cursor: Point, points: tuple[Point, ...] = ()) -> None:
        op = self.op
        inputs.lease(op.context).check_expiry()
        op.frame.check_age()
        op.target.check(op.frame, *points)
        if op.target.cursor() != cursor:
            raise FrameRefusal("cursor_moved")

    def capture(self, cursor: Point | None = None, *, points: tuple[Point, ...] = ()) -> Any:
        op = self.op
        frame = op.frame
        expected = frame.cursor if cursor is None else cursor
        if self.minimum_budget:
            self.require_budget(self.minimum_budget)
        self.check(expected, points)
        pixels = op.target.capture(frame.region)
        self.check(expected, points)
        if not same_pixels(self.guard.crop(pixels), self.proof):
            raise FrameRefusal("guard_changed")
        op.frame = replace(frame, pixels=pixels, cursor=expected)
        return pixels

    def validate_cells(self, cells: Iterable[Cell]) -> None:
        for cell in cells:
            if isinstance(cell, StateSamples):
                actual = self.bound(cell.region)
                crops: list[Any] = []
                for region in cell.samples.values():
                    sample = self.bound(region)
                    if actual.shape != sample.shape or any(same_pixels(sample, c) for c in crops):
                        raise FrameRefusal("ambiguous_state_samples")
                    crops.append(sample)
                    self.samples[region] = sample
            else:
                self.bound(cell)

    def stable(self, regions: tuple[Rectangle, ...], baseline: Any, cursor: Point,
               *, points: tuple[Point, ...] = ()) -> bool:
        """Await a changed, settled visual result; never re-send a gesture."""
        if not regions:
            self.capture(cursor, points=points)
            return True
        previous = None
        deadline = time.monotonic() + max(2 * self.settle, self.op.timeout / 1000)
        while True:
            self.check(cursor, points)
            inputs.sleep(self.op.context, self.settle)
            current = self.capture(cursor, points=points)
            if any(not same_pixels(r.crop(current), r.crop(baseline)) for r in regions):
                if previous is not None and all(same_pixels(r.crop(current), r.crop(previous)) for r in regions):
                    return True
                previous = current
            else:
                previous = None
            if time.monotonic() >= deadline:
                return False

    def remember_input(self, receipt: dict[str, Any]) -> None:
        sent = receipt.get("input_sent", False)
        if sent is True or (sent is None and self.data["input_sent"] is False):
            self.data["input_sent"] = sent
        if receipt.get("pointer_moved"):
            self.data["pointer_moved"] = True

    def deliver(self, action: Callable[[CheckedAction], None], *, proof: tuple[Rectangle, ...] = (),
                points: tuple[Point, ...] = ()) -> None:
        op = self.op
        self.check(op.frame.cursor, points)
        if proof:
            op.target.validate(op.frame, (self.guard, *proof), points, op.frame.cursor, {})
        receipt: dict[str, Any] = {}
        child = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, receipt)
        if proof:
            expected = points[0] if points else op.frame.cursor
            child.before_gesture = lambda: op.target.validate(op.frame, (self.guard, *proof), points, expected, {})
        try:
            action(child)
        finally:
            self.remember_input(receipt)

    def key(self, key: str, changes: tuple[Rectangle, ...], *, proof: tuple[Rectangle, ...]) -> None:
        baseline, cursor = self.pixels, self.op.frame.cursor
        self.deliver(lambda op: gestures.keypress(op, key, (), 60, self.guard, "strict"), proof=proof)
        if not self.stable(changes, baseline, cursor):
            raise FrameRefusal("panel_effect_unverified")

    def hover(self, hit: Rectangle, changes: tuple[Rectangle, ...]) -> bool:
        baseline = self.pixels
        cursor = self.op.frame.screen(hit.center)
        if cursor == self.op.frame.cursor:
            return False
        self.deliver(lambda op: op.point_input(hit.center, self.guard, "strict"), points=(cursor,))
        return self.stable(changes, baseline, cursor, points=(cursor,))

    def park(self) -> None:
        self.hover(self.guard, ())
        self.capture()

    def tooltip(self, hit: Rectangle, fields: tuple[Rectangle, ...]) -> tuple[Any, Rectangle] | None:
        from winact_mcp.core.tooltip import find_tooltip

        self.park()
        baseline = self.pixels
        if not self.hover(hit, fields):
            return None
        first = self.pixels
        self.capture()
        bounds = find_tooltip(baseline, first, self.pixels, hit.center)
        if bounds is None:
            return None
        return baseline, bounds

    def scroll(self, target: Rectangle, direction: str, changes: tuple[Rectangle, ...],
               proof: tuple[Rectangle, ...]) -> bool:
        baseline = self.pixels
        cursor = self.op.frame.screen(target.center)
        self.deliver(lambda op: gestures.scroll(op, target.center, direction, 1, 0, False, False,
                                                self.guard, "strict"), proof=proof, points=(cursor,))
        return self.stable(changes, baseline, cursor, points=(cursor,))

    def title(self, panel: str, region: Rectangle) -> bool:
        value = self.text(region)
        return value is not None and clean(value) in TITLES[panel]

    def require_title(self, panel: str, region: Rectangle) -> None:
        if not self.title(panel, region):
            raise FrameRefusal(f"{panel}_panel_unverified")

    def text(self, region: Rectangle, pixels: Any = None) -> str | None:
        from winact_mcp.ocr.reading import read_crop

        crop = region.crop(self.pixels if pixels is None else pixels)
        # Hash small cells only; avoid re-running local OCR for stationary labels.
        key = (crop.shape, sha256(crop.tobytes()).digest())
        if key not in self.memo:
            self.require_budget(max(1, self.minimum_budget))
            result = read_crop(self.op.context, crop, language=self.language, kind="text", min_confidence=0.8)
            self.check(self.op.frame.cursor)
            value = result.text
            confirmed = result.confidence is not None and result.confidence >= 0.8
            if len(self.memo) >= 1024:
                self.memo.clear()
            self.memo[key] = value if result.status == "confirmed" and confirmed and value and len(value) <= 1024 else None
        return self.memo[key]

    def state(self, cell: StateSamples, pixels: Any = None) -> str | None:
        pixels = self.pixels if pixels is None else pixels
        actual = cell.region.crop(pixels)
        matches = [key for key, r in cell.samples.items() if same_pixels(actual, self.samples[r])]
        return matches[0] if len(matches) == 1 else None

    def read(self, key: str, cell: Cell, pixels: Any = None) -> Any:
        raw = self.state(cell, pixels) if isinstance(cell, StateSamples) else self.text(cell, pixels)
        return None if raw is None else parse_cell(key, raw)

    def scrollbar(self, layout: Scrollbar | StateSamples) -> str | None:
        if isinstance(layout, StateSamples):
            result = self.state(layout)
            return result if result in {"top", "middle", "bottom", "all"} else None
        if layout.track not in self.thumbs:
            sample = layout.thumb_sample.crop(self.pixels).reshape(-1, 3)
            if not np.all(sample == sample[0]):
                return None
            self.thumbs[layout.track] = sample[0].copy()
        track = layout.track.crop(self.pixels)
        positions = np.flatnonzero((track == self.thumbs[layout.track]).all(axis=2).mean(axis=1) >= 0.75)
        if len(positions) < 3 or positions[-1] - positions[0] + 1 != len(positions):
            return None
        top, bottom = positions[0] <= 1, positions[-1] >= len(track) - 2
        return "all" if top and bottom else "top" if top else "bottom" if bottom else "middle"


def inside(inner: Rectangle, outer: Rectangle) -> bool:
    return (outer.left <= inner.left and outer.top <= inner.top
            and inner.left + inner.width <= outer.left + outer.width
            and inner.top + inner.height <= outer.top + outer.height)


def region(cell: Cell) -> Rectangle:
    return cell.region if isinstance(cell, StateSamples) else cell
