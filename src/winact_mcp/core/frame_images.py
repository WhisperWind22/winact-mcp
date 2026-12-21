"""Select visual evidence without changing the pixel coordinates of its frame."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH
from winact_mcp.core.region_capture import NamedRegion
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle

_OVERVIEW_SIDE = 960
_TILE = 8


def overview(pixels: Any) -> Any:
    import numpy as np
    from PIL import Image

    height, width = pixels.shape[:2]
    if max(height, width) <= _OVERVIEW_SIDE:
        return pixels
    image = Image.fromarray(pixels)
    image.thumbnail((max(1, round(width * _OVERVIEW_SIDE / max(width, height))),
                     max(1, round(height * _OVERVIEW_SIDE / max(width, height)))), Image.Resampling.LANCZOS)
    return np.asarray(image)


def validate_named_regions(regions: list[NamedRegion], *, paired: bool = False) -> None:
    if not regions or len({r.id for r in regions}) != len(regions):
        raise FrameRefusal("invalid_regions")
    width = max(r.width for r in regions) * (2 if paired else 1)
    height = sum(r.height for r in regions)
    if width > MAX_CAPTURE_WIDTH or height > MAX_CAPTURE_HEIGHT or width * height > MAX_CAPTURE_PIXELS:
        raise FrameRefusal("regions_too_large")


def crop_sheet(frame: Frame, regions: list[tuple[str, Rectangle]]) -> tuple[list[dict[str, Any]], Any]:
    import numpy as np

    width = max(r.width for _, r in regions)
    height = sum(r.height for _, r in regions)
    sheet = (regions[0][1].crop(frame.pixels) if len(regions) == 1 else
             np.zeros((height, width, 3), dtype=np.uint8))
    rows = []
    offset = 0
    for name, region in regions:
        if len(regions) > 1:
            sheet[offset:offset + region.height, :region.width] = region.crop(frame.pixels)
        rows.append({
            "id": name, "origin": list(frame.screen((region.left, region.top))),
            "frame_origin": [region.left, region.top],
            "sheet": {"left": 0, "top": offset, "width": region.width, "height": region.height},
        })
        offset += region.height
    return rows, sheet


def comparison_sheet(
    before: Frame, after: Frame, regions: list[tuple[str, Rectangle]],
) -> tuple[list[dict[str, Any]], Any] | None:
    """Place the same named native crops side by side; never fill missing evidence."""
    import numpy as np

    if before.window != after.window:
        return None
    dx = after.region.left - before.region.left
    dy = after.region.top - before.region.top
    if any(r.left + dx < 0 or r.top + dy < 0 or r.left + dx + r.width > before.region.width
           or r.top + dy + r.height > before.region.height for _, r in regions):
        return None
    column = max(r.width for _, r in regions)
    sheet = np.zeros((sum(r.height for _, r in regions), 2 * column, 3), dtype=np.uint8)
    rows = []
    top = 0
    for name, r in regions:
        origin = [after.region.left + r.left, after.region.top + r.top]
        row: dict[str, Any] = {
            "id": name, "origin": origin,
            "window_origin": [origin[0] - after.window.bounds.left, origin[1] - after.window.bounds.top],
        }
        for phase, frame, left, x, y in (
            ("before", before, 0, r.left + dx, r.top + dy),
            ("after", after, column, r.left, r.top),
        ):
            sheet[top:top + r.height, left:left + r.width] = frame.pixels[y:y + r.height, x:x + r.width]
            row[phase] = {"frame_origin": [x, y],
                          "sheet": {"left": left, "top": top, "width": r.width, "height": r.height}}
        rows.append(row)
        top += r.height
    return rows, sheet


def _difference(first: Any, second: Any, threshold: int) -> Any:
    import numpy as np

    # One byte plane at a time; don't widen three channels of a window capture.
    # Signed subtraction prevents wraparound near black and white.
    mask = np.zeros(first.shape[:2], dtype=bool)
    for channel in range(3):
        diff = np.subtract(first[..., channel], second[..., channel], dtype=np.int16)
        np.abs(diff, out=diff)
        mask |= diff > threshold
    return mask


@dataclass(frozen=True, slots=True)
class Delta:
    status: str
    regions: tuple[Rectangle, ...] = ()
    motion_filtered: bool = False
    cursor_filtered: bool = False


def _exclude_pointer(mask: Any, motion: Any, frames: tuple[Frame, ...]) -> bool:
    if all(frame.cursor == frames[0].cursor for frame in frames[1:]):
        return False
    filtered = False
    height, width = mask.shape
    scope = frames[-1].region
    # A hardware cursor is usually absent. Bound the exclusion for windows
    # that draw a software pointer into their own pixels.
    for px, py in {frame.cursor for frame in frames}:
        x, y = px - scope.left, py - scope.top
        x0, y0, x1, y1 = max(0, x - 4), max(0, y - 4), min(width, x + 28), min(height, y + 28)
        if x0 < x1 and y0 < y1:
            within = mask[y0:y1, x0:x1]
            animated = motion[y0:y1, x0:x1]
            filtered = filtered or bool(within.any() or animated.any())
            within[...] = False
            animated[...] = False
    return filtered


def _changed_bounds(mask: Any, padding: int, max_regions: int) -> tuple[Rectangle, ...] | None:
    import numpy as np

    height, width = mask.shape
    # Sparse tiles keep connected-component work bounded even for large windows.
    tile = max(_TILE, padding)
    active = np.logical_or.reduceat(np.logical_or.reduceat(mask, np.arange(0, height, tile), axis=0),
                                    np.arange(0, width, tile), axis=1)
    coordinates = np.argwhere(active)
    if len(coordinates) > 4096:
        return None
    cells = {(int(y), int(x)) for y, x in coordinates}
    regions: list[Rectangle] = []
    for y, x in coordinates:
        vy, vx = int(y), int(x)
        if (vy, vx) not in cells:
            continue
        if len(regions) == max_regions:
            return None
        queue = [(vy, vx)]
        cells.remove((vy, vx))
        left = right = vx
        top = bottom = vy
        for cy, cx in queue:
            left, right = min(left, cx), max(right, cx)
            top, bottom = min(top, cy), max(bottom, cy)
            for yy in range(cy - 1, cy + 2):
                for xx in range(cx - 1, cx + 2):
                    if (yy, xx) in cells:
                        cells.remove((yy, xx))
                        queue.append((yy, xx))
        iy, ix = np.nonzero(mask[top * tile:(bottom + 1) * tile, left * tile:(right + 1) * tile])
        x0, x1 = max(0, left * tile + int(ix.min()) - padding), min(width, left * tile + int(ix.max()) + 1 + padding)
        y0, y1 = max(0, top * tile + int(iy.min()) - padding), min(height, top * tile + int(iy.max()) + 1 + padding)
        regions.append(Rectangle(left=x0, top=y0, width=x1 - x0, height=y1 - y0))
    return tuple(regions)


def delta_regions(baseline: Frame, first: Frame, current: Frame, *, padding: int,
                  max_regions: int, ignore: list[Rectangle]) -> Delta:
    mask = _difference(current.pixels, baseline.pixels, 6)
    motion = _difference(first.pixels, current.pixels, 6)
    for region in ignore:
        for mask_ in (mask, motion):
            mask_[region.top:region.top + region.height, region.left:region.left + region.width] = False
    pointer = _exclude_pointer(mask, motion, (baseline, first, current))
    motion_count = int(motion.sum())
    mask[motion] = False
    count = int(mask.sum())
    if not count:
        if motion_count > 0.35 * mask.size:
            return Delta("ambiguous_motion", motion_filtered=True, cursor_filtered=pointer)
        status = "motion_filtered" if motion_count else "cursor_filtered" if pointer else "unchanged"
        return Delta(status, motion_filtered=bool(motion_count), cursor_filtered=pointer)
    regions = None if count > 0.35 * mask.size else _changed_bounds(mask, padding, max_regions)
    if regions:
        width = max(r.width for r in regions)
        height = sum(r.height for r in regions)
        if width * height < mask.size and height <= MAX_CAPTURE_HEIGHT:
            return Delta("changed", regions, bool(motion_count), pointer)
    return Delta("ambiguous_changes", motion_filtered=bool(motion_count), cursor_filtered=pointer)
