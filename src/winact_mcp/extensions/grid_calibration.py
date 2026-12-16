"""Fit a square inventory lattice to an observation, never to monitor dimensions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from winact_mcp.state.frames import FrameRefusal, Rectangle


@dataclass(frozen=True)
class _Axis:
    start: int
    span: int
    score: float


def _ridges(plane: Any) -> Any:
    import numpy as np

    # Count narrow bright or dark strokes, not the single edge of a panel.
    center = plane[:, 2:-2]
    left = center - plane[:, :-4]
    right = center - plane[:, 4:]
    return np.pad(((left >= 8) & (right >= 8)) | ((left <= -8) & (right <= -8)), ((0, 0), (2, 2)))


def _axis(lines: Any, size: int) -> list[_Axis]:
    import numpy as np

    profile = lines.mean(axis=0)
    peaks = np.flatnonzero((profile > np.median(profile) + .035) &
                           (profile >= np.roll(profile, 1)) & (profile > np.roll(profile, -1)))
    if len(peaks) < size * .6:
        return []
    peaks = np.sort(peaks[np.argsort(-profile[peaks])[:80]])
    # Hypothesize pitch from widely separated interior rulings. The outer
    # bevels need not have the same colour or thickness as the separators.
    first, last = np.triu_indices(len(peaks), k=1)
    offsets = np.arange(1, size)
    strength = np.maximum(profile - np.median(profile), 0)
    candidates: dict[tuple[int, int], float] = {}
    for lo, hi in ((1, size - 1), (2, size - 1), (1, size - 2), (2, size - 2)):
        pitch = (peaks[last] - peaks[first]) / (hi - lo)
        start = peaks[first] - pitch * lo
        valid = (pitch >= 7) & (start >= -2) & (start + pitch * size <= len(profile) + 2)
        if not valid.any():
            continue
        expected = np.rint(start[valid, None] + pitch[valid, None] * offsets).astype(int)
        nearby = expected[:, :, None] + np.arange(-2, 3)
        hits = np.take_along_axis(nearby, strength[nearby].argmax(axis=2, keepdims=True), axis=2)[:, :, 0]
        weights = strength[hits]
        strong = weights > .065
        scores = weights.mean(axis=1) * strong.mean(axis=1)
        for i in np.argsort(-scores)[:24]:
            if strong[i].sum() < (size - 1) * .65:
                continue
            x, y = offsets[strong[i]], hits[i, strong[i]]
            slope = float((x - x.mean()) @ (y - y.mean()) / ((x - x.mean()) ** 2).sum())
            origin = round(float(y.mean() - slope * x.mean()))
            span = round(slope * size)
            if origin < -1 or origin + span > len(profile) + 1:
                continue
            key = max(0, origin), min(span, len(profile) - max(0, origin))
            candidates[key] = max(candidates.get(key, 0), float(scores[i]))
    return [_Axis(*key, score) for key, score in sorted(candidates.items(), key=lambda row: -row[1])[:32]]


def _support(lines: Any, axis: _Axis, cross: _Axis, size: int) -> float:
    import numpy as np

    view = lines[cross.start:cross.start + cross.span]
    indices = np.rint(np.linspace(axis.start, axis.start + axis.span, size + 1)).astype(int)
    band = (indices[:, None] + np.arange(-2, 3)).clip(0, view.shape[1] - 1)
    coverage = view[:, band].mean(axis=0).max(axis=1)
    radius = min(5, max(2, axis.span // (size * 5)))
    edges = (indices[[0, -1], None] + np.arange(-radius, radius + 1)).clip(0, view.shape[1] - 1)
    border = view[:, edges].mean(axis=0).max(axis=1)
    if border.min() < .32 or (coverage[1:-1] >= .24).mean() < .65:
        return 0
    # A 24-cell lattice also contains many apparent 12-cell windows.
    # Reward full-length lines and penalize an equally strong half-step.
    mid = (indices[:-1] + indices[1:]) // 2
    between = view[:, mid[:, None] + np.arange(-1, 2)].mean(axis=0).max(axis=1)
    # A shifted fit can end on an internal ruling. Check whether the same
    # sequence continues beyond it, including the bevel of the true edge.
    pitch = round(axis.span / size)
    outside = indices[[0, -1]] + np.array([-pitch, pitch])
    continuation = 0.0
    for pos in outside:
        if 0 <= pos < view.shape[1]:
            continuation += float(view[:, max(0, pos - radius):pos + radius + 1].mean(axis=0).max())
    return float(coverage[1:-1].mean() - between.mean() + .20 * border.mean() - .16 * continuation)


def calibrate(pixels: Any, size: int | None = None) -> tuple[Rectangle, int]:
    """Refuse weak, clipped or competing lattices. Never reuse a previous fit."""
    import numpy as np

    if size not in (None, 12, 24):
        raise FrameRefusal('invalid_grid_size')
    if min(pixels.shape[:2]) < 84:
        raise FrameRefusal('grid_not_found')
    plane = pixels[:, :, 0].astype(np.int16)
    vertical, horizontal = _ridges(plane), _ridges(plane.T)
    matches = []
    for count in (12, 24):
        xs, ys = _axis(vertical, count), _axis(horizontal, count)
        for x in xs:
            for y in ys:
                if abs(x.span - y.span) > max(3, x.span * .008):
                    continue
                a = _support(vertical, x, y, count)
                if a < .13:
                    continue
                b = _support(horizontal, y, x, count)
                if b < .13:
                    continue
                # The support bands tolerate resampling. Within those
                # bands prefer the least-squares fit to the strongest peaks,
                # not a shifted fit that happens to include more bevel.
                matches.append(((a + b + x.score + y.score) * count, count, x, y))
    if not matches:
        raise FrameRefusal('grid_not_found')
    score, n, left, top = max(matches, key=lambda match: match[0])
    for other, cells, x, y in matches:
        if other >= score * .97 and (cells != n or abs(x.start - left.start) > 3 or abs(y.start - top.start) > 3
                                     or abs(x.span - left.span) > 4 or abs(y.span - top.span) > 4):
            raise FrameRefusal('grid_ambiguous')
    if size is not None and size != n:
        raise FrameRefusal('grid_size_mismatch')
    return Rectangle(left=left.start, top=top.start, width=left.span, height=top.span), n
