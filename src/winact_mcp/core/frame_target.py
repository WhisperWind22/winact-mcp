"""Validate window, display, cursor and region evidence around each capture."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import time
from typing import Any, cast

from winact_mcp.backends.capture import (
    MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH, CaptureRegion, capture_frame_to_rgb_array,
)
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

    @staticmethod
    def _scope(window: FrameWindow, bounds: tuple[int, int, int, int], region: Rectangle | None) -> CaptureRegion:
        vl, vt, vr, vb = bounds
        rect = window.bounds
        left, top = max(vl, rect.left), max(vt, rect.top)
        right, bottom = min(vr, rect.left + rect.width), min(vb, rect.top + rect.height)
        if right <= left or bottom <= top:
            raise FrameRefusal("outside_window")
        if region is not None:
            x, y = rect.left + region.left, rect.top + region.top
            if x < left or y < top or x + region.width > right or y + region.height > bottom:
                raise FrameRefusal("outside_window")
            scope = CaptureRegion(x, y, region.width, region.height)
        else:
            scope = CaptureRegion(left, top, right - left, bottom - top)
        if (scope.width > MAX_CAPTURE_WIDTH or scope.height > MAX_CAPTURE_HEIGHT
                or scope.width * scope.height > MAX_CAPTURE_PIXELS):
            raise FrameRefusal("frame_too_large")
        return scope

    def observe(self, hwnd: int, region: Rectangle | None, *, ttl_seconds: int = FRAME_TTL) -> Frame:
        window, bounds = self._window(hwnd)
        scope = self._scope(window, bounds, region)
        cursor = self.cursor()
        frame = Frame(window, scope, self.capture(scope), cursor, time.monotonic() + ttl_seconds)
        self.check(frame)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        return frame

    def result_scope(self, frame: Frame, regions: list[Rectangle]) -> CaptureRegion:
        window, bounds = self._window(frame.window.hwnd)
        if window != frame.window:
            raise FrameRefusal("window_or_display_changed")
        if not regions:
            return frame.region
        captures = [self._scope(window, bounds, r) for r in regions]
        captures.append(frame.region)
        left, top = min(r.left for r in captures), min(r.top for r in captures)
        right, bottom = max(r.left + r.width for r in captures), max(r.top + r.height for r in captures)
        return self._scope(window, bounds, Rectangle(left=left - window.bounds.left, top=top - window.bounds.top,
                                                     width=right - left, height=bottom - top))

    def refresh(self, frame: Frame, scope: CaptureRegion, cursor: Point, *, ttl_seconds: int = FRAME_TTL) -> Frame:
        self.check(frame)
        pixels = self.capture(scope)
        self.check(frame)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        return replace(frame, region=scope, pixels=pixels, cursor=cursor, guards=(),
                       expires=time.monotonic() + ttl_seconds)

    def check_state(self, frame: Frame) -> None:
        if not frame.guards:
            return
        self.validate(frame, frame.guards, (), frame.cursor, {})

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
