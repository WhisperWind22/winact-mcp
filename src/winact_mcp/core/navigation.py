"""Pure trail geometry in Cartesian XYZ coordinates with Y up."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from itertools import pairwise
from typing import NamedTuple

Position = tuple[float, float, float]


def heading(x: float, z: float) -> float | None:
    return math.degrees(math.atan2(x, z)) % 360 if x or z else None


def delta(start: float | None, end: float | None) -> float | None:
    return None if start is None or end is None else (end - start + 180) % 360 - 180


def height_and_radius(position: Position, endpoint: Position) -> tuple[float, float]:
    return abs(position[1] - endpoint[1]), math.hypot(position[0] - endpoint[0], position[2] - endpoint[2])


def travel_course(start: Sequence[float], end: Sequence[float], *,
                  min_horizontal: float) -> tuple[float, float, float | None]:
    """Return horizontal distance, signed rise, and bearing if far enough."""
    dx, dy, dz = (b - a for a, b in zip(start, end))
    horizontal = math.hypot(dx, dz)
    return horizontal, dy, heading(dx, dz) if horizontal >= min_horizontal else None


def _project_segment(position: Position, a: Position, b: Position, length: float) -> tuple[float, Position]:
    x, y, z = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    fraction = min(1., max(0., ((position[0] - a[0]) * x + (position[1] - a[1]) * y
                                + (position[2] - a[2]) * z) / (length * length)))
    return fraction, (a[0] + fraction * x, a[1] + fraction * y, a[2] + fraction * z)


class TrailProjection(NamedTuple):
    segment_index: int
    start_progress: float
    length: float
    deviation: float
    progress: float
    nearest: Position


def project_trail(position: Position, points: Iterable[Position]) -> Iterator[TrailProjection]:
    """Project onto each nonzero segment, retaining its original start index."""
    walked = 0.
    for index, (a, b) in enumerate(pairwise(points)):
        length = math.dist(a, b)
        if not length:
            continue
        fraction, near = _project_segment(position, a, b, length)
        yield TrailProjection(index, walked, length, math.dist(position, near), walked + fraction * length, near)
        walked += length


def trail_length_outside_sphere(points: Iterable[Position], center: Position, radius: float) -> float | None:
    """Return the trail length, or None if any point or segment touches the sphere."""
    trail = iter(points)
    a = next(trail, None)
    if a is None:
        return 0.
    if math.dist(a, center) <= radius:
        return None
    length = 0.
    for b in trail:
        span = math.dist(a, b)
        if span:
            _, near = _project_segment(center, a, b, span)
            if math.dist(center, near) <= radius:
                return None
            length += span
        a = b
    return length


def is_turn(a: Position, b: Position, c: Position, *, spatial_leg_product: float = 0.) -> bool:
    """Detect a corner in the horizontal plane, or in 3D if given the leg length product."""
    ux, uz = b[0] - a[0], b[2] - a[2]
    vx, vz = c[0] - b[0], c[2] - b[2]
    legs = math.hypot(ux, uz) * math.hypot(vx, vz)
    dot = ux * vx + uz * vz
    if legs > .25 and dot <= .9063 * legs:  # 25 degrees in the horizontal plane
        return True
    return spatial_leg_product > .25 and dot + (b[1] - a[1]) * (c[1] - b[1]) <= .9063 * spatial_leg_product
