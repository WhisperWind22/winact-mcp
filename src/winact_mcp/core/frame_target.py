"""Validate window, display, cursor and region evidence around each capture."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time
from typing import Any, cast

from winact_mcp.backends.capture import (
    MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH, CaptureRegion, capture_frame_to_rgb_array,
)
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, FrameWindow, Point, Rectangle


class ForegroundChanged(FrameRefusal):
    """The observed foreground was replaced between identity samples."""

    def __init__(self) -> None:
        super().__init__("stale_frame")


class TargetChanged(FrameRefusal):
    """Keep the legacy refusal code and carry only non-content diagnostics."""

    def __init__(self, code: str, before: FrameWindow, row: Mapping[str, Any],
                 generation: int | None, *, recipient_issue: str | None = None,
                 hit: Mapping[str, Any] | None = None, root: Mapping[str, Any] | None = None,
                 capture_hwnd: int | None = None, blocker: Mapping[str, Any] | None = None) -> None:
        super().__init__(code)
        hwnd, pid, rect = row.get("hwnd"), row.get("process_id"), row.get("rect")
        self.detail = {
            "from_hwnd": before.hwnd,
            "from_pid": before.pid,
            "to_hwnd": hwnd if type(hwnd) is int and hwnd > 0 else None,
            "to_pid": pid if type(pid) is int and pid > 0 else None,
            "hwnd_changed": hwnd != before.hwnd if hwnd else None,
            "focus_lost": hwnd != before.hwnd if hwnd else None,
            "process_changed": (pid != before.pid or row.get("process", "") != before.process) if pid else None,
            "title_changed": row["title"] != before.title if "title" in row else None,
            "geometry_changed": any(rect.get(k) != v for k, v in before.bounds.as_monitor().items()) if rect else None,
            "display_changed": generation != before.generation if generation is not None else None,
            "point_occluded": recipient_issue is not None,
        }
        if row.get("minimized") is True:
            self.detail["target_issue"] = "foreground_minimized"
        if recipient_issue:
            self.detail["recipient_issue"] = recipient_issue
        for label, window in (("hit_window", hit), ("hit_root_window", root), ("visual_blocker", blocker)):
            if window:
                self.detail[label] = {
                    key: value for key in ("hwnd", "process_id")
                    if type(value := window.get(key)) is int and value > 0
                }
        if type(capture_hwnd) is int and capture_hwnd > 0:
            self.detail["mouse_capture_hwnd"] = capture_hwnd


def same_pixels(a: Any, b: Any) -> bool:
    import numpy as np

    return bool(np.array_equal(a, b))


def guard_coordinates(frame: Frame, region: Rectangle) -> dict[str, Any]:
    left, top = frame.screen((region.left, region.top))
    window = frame.window.bounds
    screen = {"left": left, "top": top, "width": region.width, "height": region.height}
    return {
        "frame": region.model_dump(),
        "window": {**screen, "left": left - window.left, "top": top - window.top},
        "screen": screen,
    }


def observation_guard_source(frame: Frame, index: int) -> str:
    if index < frame.required_guard_count:
        return "explicit_landmark"
    region = frame.guards[index]
    if (region.left, region.top, region.width, region.height) == (0, 0, frame.region.width, frame.region.height):
        return "whole_capture"
    return "result_guard"


class GuardChanged(FrameRefusal):
    """Retain a bounded difference mask, never a copy of either source image."""

    def __init__(self, frame: Frame, index: int, region: Rectangle, source: str, old: Any, new: Any,
                 *, reference: Rectangle | None = None, thumbnail: bool = True) -> None:
        import numpy as np

        super().__init__("guard_changed")
        changed = max_delta = outside_count = 0
        landmarks = () if source == "explicit_landmark" else frame.guards[:frame.required_guard_count]
        scale = (max(region.width, region.height) + 63) // 64
        width, height = (region.width + scale - 1) // scale, (region.height + scale - 1) // scale
        self.thumbnail = np.empty((height, width), dtype=np.uint8) if thumbnail else None
        columns = np.arange(0, region.width, scale) if thumbnail else None
        # Bounded strips aligned to thumbnail rows so single-pixel differences
        # survive downscaling without ever exposing either original color.
        strip = max(1, 128 // scale) * scale
        for y in range(0, region.height, strip):
            delta = np.subtract(new[y:y + strip], old[y:y + strip], dtype=np.int16)
            np.abs(delta, out=delta)
            mask = np.any(delta, axis=2)
            changed += int(np.count_nonzero(mask))
            max_delta = max(max_delta, int(delta.max()))
            if self.thumbnail is not None:
                by_row = np.logical_or.reduceat(mask, np.arange(0, len(mask), scale), axis=0)
                self.thumbnail[y // scale:y // scale + len(by_row)] = np.logical_or.reduceat(
                    by_row, columns, axis=1,
                ).astype(np.uint8) * 255
            if landmarks:
                for box in landmarks:
                    left = max(0, box.left - region.left)
                    right = min(region.width, box.left + box.width - region.left)
                    top = max(0, box.top - region.top - y)
                    bottom = min(len(mask), box.top + box.height - region.top - y)
                    if right > left and bottom > top:
                        mask[top:bottom, left:right] = False
                outside_count += int(np.count_nonzero(mask))
        total = region.width * region.height
        checked = guard_coordinates(frame, region)
        self.detail: dict[str, Any] = {
            "guard_index": index,
            "region": checked["frame"],
            "observed_region": guard_coordinates(frame, reference) if reference is not None and reference != region else checked,
            "checked_region": checked,
            "source": source,
            "changed_pixels": changed,
            "total_pixels": total,
            "changed_ratio": changed / total,
            "max_channel_delta": max_delta,
            "guidance": (
                "Take a fresh observe with guard_regions around stable target landmarks, "
                "or narrow the capture to the panel with observe.region. Keep strict checks enabled."
                if source == "whole_capture" else
                "Take a fresh observe with guard_regions on stable landmarks that still identify "
                "the intended panel or control. Keep strict checks enabled."
            ),
        }
        if frame.required_guard_count:
            self.detail["changed_pixels_outside_landmarks"] = outside_count
        self.thumbnail_metadata = {
            "kind": "changed_pixel_mask", "width": width, "height": height, "source_px_per_pixel": scale,
        } if self.thumbnail is not None else None
        if source == "explicit_landmark" and min(region.width, region.height) >= 9:
            # Only consider the center of a caller-selected landmark, not
            # an arbitrary quiet area of a window. It is a hint, not evidence.
            width, height = max(9, region.width // 2), max(9, region.height // 2)
            x, y = (region.width - width) // 2, (region.height - height) // 2
            center = old[y:y + height, x:x + width]
            if same_pixels(center, new[y:y + height, x:x + width]) and np.any(center != center[0, 0]):
                self.detail["candidate_guard_region"] = Rectangle(
                    left=region.left + x, top=region.top + y, width=width, height=height,
                ).model_dump()
                self.detail["guidance"] = (
                    "The candidate was unchanged in these two captures. Use it in guard_regions "
                    "on a fresh observe only if you can verify that it still identifies the intended "
                    "panel or control. Keep strict checks enabled."
                )


class FrameTarget:
    def __init__(self, backends: Mapping[str, Any], capture: Callable[[CaptureRegion], Any]) -> None:
        self._backends = backends
        self._capture = capture

    @staticmethod
    def _matches_window(row: Mapping[str, Any], hwnd: int) -> bool:
        return (hwnd > 0 and row.get("hwnd") == hwnd and bool(row.get("process_id"))
                and bool(row.get("visible")) and not row.get("minimized") and bool(row.get("rect")))

    @staticmethod
    def _identity(row: Mapping[str, Any], generation: int) -> FrameWindow:
        return FrameWindow(row["hwnd"], row["process_id"], row.get("process", ""), row["title"],
                           CaptureRegion.from_mapping(row["rect"]), generation)

    def _window(self, hwnd: int) -> tuple[FrameWindow, tuple[int, int, int, int]]:
        row = self._backends["active_window"]()
        if not self._matches_window(row, hwnd):
            raise FrameRefusal("target_mismatch")
        topology = self._backends["display_topology"].snapshot()
        return self._identity(row, topology.generation), topology.virtual_bounds

    def _check_window(self, expected: FrameWindow, *points: Point) -> tuple[int, int, int, int]:
        try:
            row = self._backends["active_window"]()
        except ActionTargetMismatchError as exc:
            raise TargetChanged("target_mismatch", expected, {}, None) from exc
        if not self._matches_window(row, expected.hwnd):
            try:
                generation = self._backends["display_topology"].snapshot().generation
            except DisplayTopologyUnavailable:
                generation = None
            raise TargetChanged("target_mismatch", expected, row, generation)
        topology = self._backends["display_topology"].snapshot()
        window = self._identity(row, topology.generation)
        if window != expected:
            raise TargetChanged("window_or_display_changed", expected, row, topology.generation)
        for point in points:
            hit = self._backends["hit_test"](*point)
            root = hit.get("root_window") or hit.get("window") or {}
            child = hit.get("window") or {}
            if (root.get("hwnd"), root.get("process_id")) != (window.hwnd, window.pid):
                raise TargetChanged("target_mismatch", expected, row, topology.generation,
                                    recipient_issue="point_window_mismatch", hit=child, root=root)
            if child.get("process_id") != window.pid or not child.get("hwnd"):
                raise TargetChanged("target_mismatch", expected, row, topology.generation,
                                    recipient_issue="child_identity_mismatch", hit=child, root=root)
        backend = self._backends.get("windows")
        obstruction = getattr(backend, "point_obstruction", None)
        if points and callable(obstruction):
            try:
                blocker = obstruction(window.hwnd, *points)
            except Exception as exc:
                raise FrameRefusal("ownership_unavailable") from exc
            if blocker is not None:
                if not isinstance(blocker, Mapping):
                    raise FrameRefusal("ownership_unavailable")
                raise TargetChanged("target_mismatch", expected, row, topology.generation,
                                    recipient_issue="point_visually_obscured", blocker=blocker)
        capture = getattr(backend, "mouse_capture_window", None)
        if points and callable(capture):
            try:
                owner = capture(window.hwnd)
            except Exception as exc:
                raise FrameRefusal("ownership_unavailable") from exc
            if type(owner) is not int or owner not in (0, window.hwnd):
                raise TargetChanged("target_mismatch", expected, row, topology.generation,
                                    recipient_issue="mouse_capture_mismatch", capture_hwnd=owner)
        return topology.virtual_bounds

    def _foreground_generation(self) -> int | None:
        monitor = self._backends.get("foreground_events")
        if monitor is None:
            return None
        generation = monitor.generation()
        if generation is None:
            raise FrameRefusal("foreground_monitor_unavailable")
        return cast(int, generation)

    def check(self, frame: Frame, *points: Point) -> None:
        self._check_window(frame.window, *points)
        if (frame.foreground_generation is not None
                and frame.foreground_generation != self._foreground_generation()):
            raise ForegroundChanged()

    def transition_pixels(self, source: FrameWindow, hwnd: int, pid: int, region: Rectangle,
                          points: tuple[Point, ...] = ()) -> Any:
        """Sample the explicitly bound destination; never issue an input frame."""
        window, bounds = self._window(hwnd)
        if window.pid != pid:
            raise FrameRefusal("target_mismatch")
        if window.generation != source.generation:
            raise FrameRefusal("window_or_display_changed")
        scope = self._scope(window, bounds, region)
        center = (scope.width // 2, scope.height // 2)
        # Signatures are crop-local, while hit testing uses physical screen pixels.
        screen = ((scope.left + center[0], scope.top + center[1]),
                  *((scope.left + x, scope.top + y) for x, y in points if (x, y) != center))
        self._check_window(window, *screen)
        pixels = self.capture(scope)
        self._check_window(window, *screen)
        return pixels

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

    def observe(self, hwnd: int, region: Rectangle | None, *, ttl_seconds: int = FRAME_TTL,
                sample_points: tuple[Point, ...] = (), actionable: bool = True,
                visible_regions: tuple[Rectangle, ...] = ()) -> Frame:
        generation = self._foreground_generation() if actionable or visible_regions or sample_points else None
        window, bounds = self._window(hwnd)
        scope = self._scope(window, bounds, region)
        # Point offsets are relative to the actual capture, not the window.
        points = tuple((scope.left + x, scope.top + y) for x, y in sample_points)
        cursor = self.cursor()
        if points:
            self._check_window(window, *points)
        visible = tuple(CaptureRegion(scope.left + r.left, scope.top + r.top, r.width, r.height)
                        for r in visible_regions)
        if visible:
            pending = Frame(window, scope, None, cursor, 0, foreground_generation=generation)
            if reason := self.regions_unoccluded(pending, visible):
                raise FrameRefusal(reason)
        frame = Frame(window, scope, self.capture(scope), cursor, time.monotonic() + ttl_seconds,
                      foreground_generation=generation)
        if points or not visible:
            self.check(frame, *points)
        if visible and (reason := self.regions_unoccluded(frame, visible)):
            raise FrameRefusal(reason)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        return frame

    def result_scope(self, frame: Frame, regions: list[Rectangle]) -> CaptureRegion:
        window = frame.window
        bounds = self._check_window(window)
        if not regions:
            return frame.region
        captures = [self._scope(window, bounds, r) for r in regions]
        captures.append(frame.region)
        left, top = min(r.left for r in captures), min(r.top for r in captures)
        right, bottom = max(r.left + r.width for r in captures), max(r.top + r.height for r in captures)
        return self._scope(window, bounds, Rectangle(left=left - window.bounds.left, top=top - window.bounds.top,
                                                     width=right - left, height=bottom - top))

    def regions_unoccluded(self, frame: Frame, regions: tuple[CaptureRegion, ...]) -> str | None:
        """Return a private evidence failure code without reclassifying target loss."""
        self.check(frame)
        check_regions = getattr(self._backends.get("windows"), "regions_unoccluded", None)
        if not callable(check_regions):
            return "ownership_unavailable"
        try:
            clear = check_regions(frame.window.hwnd, regions)
        except Exception:
            # The optional native Z-order query can fail while the action's
            # foreground is still valid. Do not turn that into paired evidence.
            return "ownership_unavailable"
        if clear is not True:
            return "occluded" if clear is False else "ownership_unavailable"
        points = tuple(dict.fromkeys(point for scope in regions for point in (
            (scope.left, scope.top),
            (scope.left + scope.width - 1, scope.top),
            (scope.left, scope.top + scope.height - 1),
            (scope.left + scope.width - 1, scope.top + scope.height - 1),
            (scope.left + scope.width // 2, scope.top + scope.height // 2),
        )))
        try:
            self.check(frame, *points)
        except TargetChanged as exc:
            if exc.detail["point_occluded"]:
                return "occluded"
            raise
        except Exception:
            # Distinguish unavailable point metadata from a failed foreground
            # check; only the former is optional comparison evidence.
            self.check(frame)
            return "ownership_unavailable"
        return None

    def refresh(self, frame: Frame, scope: CaptureRegion, cursor: Point, *, ttl_seconds: int = FRAME_TTL) -> Frame:
        self.check(frame)
        pixels = self.capture(scope)
        self.check(frame)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        captured_at = time.monotonic()
        return Frame(frame.window, scope, pixels, cursor, captured_at + ttl_seconds,
                     pending=frame.pending, captured_at=captured_at, foreground_generation=frame.foreground_generation)

    def check_state(self, frame: Frame, *, pixel_guards: bool = True,
                    cursor: Point | None = None, points: tuple[Point, ...] = (),
                    warn_automatic: Callable[[dict[str, Any]], None] | None = None) -> None:
        if not frame.guards:
            if frame.foreground_generation is not None:
                self.check(frame)
            return
        guards = frame.guards if pixel_guards else frame.guards[:frame.required_guard_count]
        index = 0

        def match(new: Any, old: Any) -> bool:
            nonlocal index
            if not same_pixels(new, old):
                region = guards[index]
                source = observation_guard_source(frame, index)
                refuse = warn_automatic is None or source == "explicit_landmark"
                change = GuardChanged(frame, index, region, source, old, new, thumbnail=refuse)
                if warn_automatic is None or source == "explicit_landmark":
                    raise change
                warn_automatic(change.detail)
            index += 1
            return True

        self.validate(frame, guards, points, frame.cursor if cursor is None else cursor, {}, pixel_match=match)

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
            try:
                for index, region in enumerate(regions):
                    reference = references.get(region, region)
                    x, y = region.left - left, region.top - top
                    new = current[y:y + region.height, x:x + region.width]
                    old = reference.crop(frame.pixels)
                    if not pixel_match(new, old):
                        raise GuardChanged(frame, index, region, "delivery_guard", old, new, reference=reference)
            finally:
                # Recheck after capture and comparison, even on refusal. Pixels
                # from a capture interrupted by target loss are not evidence.
                self.check(frame, *points)
        if self.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        frame.check_age()
