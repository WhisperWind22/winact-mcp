"""Recognize the shape of a detached percent glyph without repairing OCR text."""
from __future__ import annotations

from typing import Any

import numpy as np


def _components(mask: Any, *, diagonal: bool) -> list[set[tuple[int, int]]]:
    remaining = set(zip(*np.nonzero(mask), strict=True))
    groups = []
    offsets: tuple[tuple[int, int], ...] = ((-1, 0), (1, 0), (0, -1), (0, 1))
    if diagonal:
        offsets += ((-1, -1), (-1, 1), (1, -1), (1, 1))
    while remaining:
        seed = remaining.pop()
        queue = [seed]
        group = {seed}
        for y, x in queue:
            for dy, dx in offsets:
                point = y + dy, x + dx
                if point in remaining:
                    remaining.remove(point)
                    group.add(point)
                    queue.append(point)
        groups.append(group)
    return groups


def _box(group: set[tuple[int, int]]) -> tuple[int, int, int, int]:
    ys, xs = zip(*group, strict=True)
    return min(ys), max(ys), min(xs), max(xs)


def _loop(group: set[tuple[int, int]]) -> bool:
    top, bottom, left, right = _box(group)
    interior = np.ones((bottom - top + 3, right - left + 3), dtype=bool)
    for y, x in group:
        interior[y - top + 1, x - left + 1] = False
    return len(_components(interior, diagonal=False)) == 2


def _boundary(mask: Any) -> int | None:
    occupied = np.flatnonzero(mask.any(axis=0))
    if occupied.size == 0:
        return None
    gaps = np.flatnonzero(np.diff(occupied) > 1)
    if gaps.size == 0:
        return None
    # The two loops and slash must visually overlap in x, unlike the
    # separate full-height digits in a literal "0/0".
    left, right = int(occupied[gaps[-1]+1]), int(occupied[-1]) + 1
    groups = _components(mask[:, left:right], diagonal=True)
    if len(groups) != 3:
        return None
    slash, *loops = sorted(groups, key=lambda group: -(_box(group)[1] - _box(group)[0]))
    top, bottom, x0, x1 = _box(slash)
    h = bottom - top + 1
    if not 9 <= h <= 72 or not h * .25 <= x1 - x0 <= h:
        return None
    high = [x for y, x in slash if y - top < h / 3]
    low = [x for y, x in slash if bottom - y < h / 3]
    if min(high) <= max(low):
        return None
    upper, lower = sorted(loops, key=lambda group: _box(group)[0])
    a, b = _box(upper), _box(lower)
    if (a[0] < top - 2 or a[1] - b[0] > h * .12 or b[1] > bottom + 2
            or not a[2] < b[2] or not a[3] < b[3]
            or not all(3 <= box[1] - box[0] + 1 <= h * .6 for box in (a, b))
            or not (_loop(upper) and _loop(lower))):
        return None
    prefix = np.flatnonzero(mask[:, :left].any(axis=1))
    return left if prefix.size and .75 * h <= prefix[-1] - prefix[0] + 1 <= 1.4 * h else None


def percent_boundary(pixels: Any) -> int | None:
    """Return the prefix width only if two contrast levels prove the same glyph."""
    height, width = pixels.shape[:2]
    if height > 96 or width > 320:
        return None
    plane = pixels.max(axis=2)
    low, high = np.percentile(plane, (50, 99))
    if high - low < 45:
        return None
    first = _boundary(plane > low + .49 * (high - low))
    if first is None:
        return None
    second = _boundary(plane > low + .61 * (high - low))
    return first if second is not None and abs(first - second) <= 1 else None
