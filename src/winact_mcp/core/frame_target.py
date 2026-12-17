"""Validate window, display, cursor and region evidence around each capture."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time
from typing import Any, cast

from winact_mcp.backends.capture import CaptureRegion, capture_frame_to_rgb_array
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, FrameWindow, Point, Rectangle


def same_pixels(a: Any, b: Any) -> bool:
    import numpy as np

    return bool(np.array_equal(a, b))


class FrameTarget:
    def __init__(self, backends: Mapping[str, Any], capture: Callable[[CaptureRegion], Any]) -> None:
        self._backends = backends
        self._capture = capture

    def _window(self, hwnd: int) -> tuple[FrameWindow, tuple[int, int, int, int]]:
        row = self._backends["active_window"]()
        if (hwnd <= 0 or row.get("hwnd") != hwnd or not row.get("process_id")
                or not row.get("visible") or row.get("minimized") or not row.get("rect")):
            raise FrameRefusal("target_mismatch")
        topology = self._backends["display_topology"].snapshot()
        window = FrameWindow(hwnd, row["process_id"], row.get("process", ""), row["title"],
                             CaptureRegion.from_mapping(row["rect"]), topology.generation)
        return window, topology.virtual_bounds

    def check(self, frame: Frame, *points: Point) -> None:
        window, _ = self._window(frame.window.hwnd)
        if window != frame.window:
            raise FrameRefusal("window_or_display_changed")
        for point in points:
            hit = self._backends["hit_test"](*point)
            root = hit.get("root_window") or hit.get("window") or {}
            if (root.get("hwnd"), root.get("process_id")) != (window.hwnd, window.pid):
                raise FrameRefusal("target_mismatch")

    def cursor(self) -> Point:
        return cast(Point, self._backends["windows"].cursor_position())

    def crop(self, frame: Frame, region: Rectangle) -> Any:
        return self.capture(CaptureRegion(*frame.screen((region.left, region.top)),
                                          region.width, region.height))

    def capture(self, region: CaptureRegion) -> Any:
        raw = self._capture(region)
        if (raw.width, raw.height) != (region.width, region.height):
            raise FrameRefusal("capture_geometry_mismatch")
        return capture_frame_to_rgb_array(raw)

    def observe(self, hwnd: int, region: Rectangle | None, *, ttl_seconds: int = FRAME_TTL) -> Frame:
        window, (vl, vt, vr, vb) = self._window(hwnd)
        rect = window.bounds
        left, top = max(vl, rect.left), max(vt, rect.top)
        right, bottom = min(vr, rect.left + rect.width), min(vb, rect.top + rect.height)
        if region is not None:
            x, y = rect.left + region.left, rect.top + region.top
            if x < left or y < top or x + region.width > right or y + region.height > bottom:
                raise FrameRefusal("outside_window")
            scope = CaptureRegion(x, y, region.width, region.height)
        else:
            scope = CaptureRegion(left, top, right - left, bottom - top)
        frame = Frame(window, scope, self.capture(scope), self.cursor(), time.monotonic() + ttl_seconds)
        self.check(frame)
        return frame

    def validate(self, frame: Frame, regions: tuple[Rectangle, ...], points: tuple[Point, ...],
                 cursor: Point, references: Mapping[Rectangle, Rectangle], *,
                 pixel_match: Callable[[Any, Any], bool] = same_pixels) -> None:
        self.check(frame, *points)
        if regions:
            # Compare every region in one capture. A hover with pixel checks
            # disabled still requires the same target, cursor and fresh frame.
            left = min(r.left for r in regions)
            top = min(r.top for r in regions)
            right = max(r.left + r.width for r in regions)
            bottom = max(r.top + r.height for r in regions)
            current = self.capture(CaptureRegion(*frame.screen((left, top)), right - left, bottom - top))
            for region in regions:
                reference = references.get(region, region)
                x, y = region.left - left, region.top - top
                if not pixel_match(current[y:y + region.height, x:x + region.width], reference.crop(frame.pixels)):
                    raise FrameRefusal("guard_changed")
            self.check(frame, *points)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        frame.check_age()
