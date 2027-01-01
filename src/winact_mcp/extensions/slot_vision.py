"""Visual evidence for inventory slots and pointer-centred carried icons."""

from __future__ import annotations

from typing import Any

import numpy as np

from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import Rectangle


def slot_match(actual: Any, expected: Any) -> bool:
    """Compare complete footprints, excluding only the outside grid ruling."""
    h, w = actual.shape[:2]
    eh, ew = expected.shape[:2]
    if min(h, w, eh, ew) < 10:
        return bool(np.array_equal(actual, expected))
    if abs(h - eh) > 1 or abs(w - ew) > 1:
        return False
    a, b = actual[1:-1, 1:-1], expected[1:-1, 1:-1]
    if a.shape != b.shape:
        # Fractional pitch gives adjacent cells one extra row or column. Check
        # that strip too: dropping it could hide evidence of an occupied cell.
        if h < eh or w < ew:
            a = np.pad(a, ((0, max(0, eh-h)), (0, max(0, ew-w)), (0, 0)), mode="edge")
        if eh < h or ew < w:
            b = np.pad(b, ((0, max(0, h-eh)), (0, max(0, w-ew)), (0, 0)), mode="edge")
    # Bound individual differences, not just an average over a large footprint.
    delta = np.subtract(a, b, dtype=np.int16)
    return bool(np.abs(delta, out=delta).max() <= 2)


def tiled_slot_match(actual: Any, reference: Any) -> bool:
    """Compare each slot of a footprint against one known-empty grid cell."""
    h, w = actual.shape[:2]
    rh, rw = reference.shape[:2]
    rows, cols = round(h / rh), round(w / rw)
    if not (1 <= rows <= 24 and 1 <= cols <= 24):
        return False
    if rows == cols == 1:
        return slot_match(actual, reference)
    # Use the same floor partition as the grid planner. Never discard a
    # remainder: every tile, including the last, has to match the reference.
    return all(slot_match(actual[y*h//rows:(y+1)*h//rows, x*w//cols:(x+1)*w//cols], reference)
               for y in range(rows) for x in range(cols))


def _rim(pixels: Any) -> Any:
    """Sample the background behind transparent margins, not the icon centre."""
    h, w = pixels.shape[:2]
    y, x = max(2, h // 6), max(2, w // 6)
    return np.concatenate([part.reshape(-1, 3) for part in (
        pixels[1:y, 1:-1], pixels[-y:-1, 1:-1], pixels[y:-y, 1:x], pixels[y:-y, -x:-1],
    )])


def placement_tint(pixels: Any) -> bool | None:
    """Read broad green/red placement feedback; it never proves occupancy."""
    if min(pixels.shape[:2]) < 10:
        return None

    def coverage(rgb: Any) -> tuple[float, float]:
        r, g, b = np.moveaxis(rgb.astype(np.int16), -1, 0)
        return float((g - np.maximum(r, b) >= 18).mean()), float((r - np.maximum(g, b) >= 18).mean())

    green, red = coverage(_rim(pixels))
    if max(green, red) > .5:
        return green > red
    # A quad-size ring can cover most of the rim while the backing is still
    # visible inside the ring. Do not infer a tint solely from coloured artwork.
    if max(green, red) > .15:
        inside_green, inside_red = coverage(pixels)
        if green > .15 and inside_green > .5:
            return True
        if red > .15 and inside_red > .5:
            return False
    return None


def _centre(pixels: Any) -> Any:
    h, w = pixels.shape[:2]
    y, x = h//2 - h//4, w//2 - w//4
    return pixels[y:y+h//2, x:x+w//2]


def _textured(pixels: Any) -> bool:
    # A single speck or grid ruling is not enough, even in an exact match.
    return all((np.ptp(pixels, axis=axis).max(axis=1) >= 24).mean() >= .2 for axis in (0, 1))


def _correlation(a: Any, b: Any) -> float:
    # Centre each channel separately. A uniform tint must neither contribute
    # evidence nor obscure the spatial correspondence of the three colours.
    a = a - a.mean(axis=(0, 1), dtype=np.float32)
    b = b - b.mean(axis=(0, 1), dtype=np.float32)
    aa, bb = (a*a).mean(), (b*b).mean()
    if min(aa, bb) < 8**2:
        return 0.0
    return min(1.0, float((a*b).mean() / np.sqrt(aa*bb)))


def _score(actual: Any, expected: Any) -> float:
    """Require a textured, matching core, not just a filled or tinted slot."""
    from PIL import Image

    h, w = expected.shape[:2]
    if min(h, w) < 10:
        return float(np.array_equal(actual, expected))
    # Preserve fine artwork that disappears in the half-resolution view.
    # A flat fill (or a border with no interior detail) is not an icon.
    if np.array_equal(actual, expected) and _textured(expected[1:-1, 1:-1]):
        return 1.0

    # A small low-pass reduction limits the effect of subpixel scaling between
    # a stored icon and its independently rendered double-size cursor sprite.
    def thumbnail(image: Any) -> Any:
        reduced = Image.fromarray(image).resize((w // 2, h // 2), Image.Resampling.BILINEAR)
        y, x = max(1, h // 16), max(1, w // 16)
        return np.asarray(reduced)[y:-y, x:-x]

    a, b = thumbnail(actual), thumbnail(expected)
    if not _textured(a) or not _textured(b):
        return 0.0
    score = _correlation(a, b)
    if score >= .90:
        return score

    # On transparent pixels the backing colour changes independently of the
    # sprite. Remove it before reduction to avoid bleeding into thin artwork.
    def foreground(image: Any) -> Any:
        bg = np.median(_rim(image), axis=0).astype(np.int16)
        clear = np.abs(image - bg).max(axis=2) <= 18
        if image.shape[:2] == (2*h, 2*w):
            # The icon doubles on a quad tab but only the target slot may
            # receive placement feedback. Its backing is then a second colour.
            slot = _centre(image)
            if placement_tint(slot) is not None:
                tint = np.median(slot, axis=(0, 1)).astype(np.int16)
                _centre(clear)[:] |= np.abs(slot - tint).max(axis=2) <= 18
        return thumbnail(np.where(clear[:, :, None], 0, image))

    a, b = foreground(actual), foreground(expected)
    score = _correlation(a, b)
    if score >= .90 or min(a.shape[:2]) < 24:
        return score
    # The held sprite is centred separately from the stored icon. Compare
    # the same interior at most one thumbnail pixel (two source pixels)
    # either side. Never wrap pixels or lower the acceptance threshold.
    core = b[1:-1, 1:-1]
    rows, cols = core.shape[:2]
    for y in range(3):
        for x in range(3):
            if x == y == 1:
                continue
            score = max(score, _correlation(a[y:y+rows, x:x+cols], core))
            if score >= .90:
                return score
    return score


def _stack_score(actual: Any, expected: Any) -> float:
    """The cursor re-typesets the white count independently of the item art."""
    from PIL import Image

    h, w = expected.shape[:2]
    if actual.shape != expected.shape or h != w or h < 60 or placement_tint(actual) is None:
        return 0.0
    margin, end = h // 20, 2 * h // 5

    def count(image: Any) -> Any:
        # Only normalize clearly separated, high-contrast glyphs. Do not
        # discard the corner when the badge is missing or runs into the art.
        patch = image[margin:end, margin:end].min(axis=2)
        y, x = np.nonzero(patch > 175)
        if not x.size:
            return None
        left, right, top, bottom = x.min(), x.max() + 1, y.min(), y.max() + 1
        if (min(left, top) == 0 or max(right, bottom) == len(patch)
                or bottom - top < h // 6 or right - left < h // 12):
            return None
        glyphs = Image.fromarray(patch[top:bottom, left:right])
        return np.asarray(glyphs.resize((12, 12), Image.Resampling.BILINEAR))[:, :, None]

    stored, held = count(expected), count(actual)
    if stored is None or held is None:
        return 0.0
    digits = _correlation(stored, held)
    if digits < .90:
        return 0.0

    # Compare both arms of the remaining L at the same native-pixel offset.
    # A matching number alone must never authorize placement.
    bottom = expected[end:-margin, margin:-margin]
    right = expected[margin:-margin, end:-margin]
    if not _textured(bottom) or not _textured(right):
        return 0.0
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            lower = actual[end+dy:h-margin+dy, margin+dx:w-margin+dx]
            score = _correlation(lower, bottom)
            if score >= .90:
                side = actual[margin+dy:h-margin+dy, end+dx:w-margin+dx]
                match = min(digits, score, _correlation(side, right))
                if match >= .90:
                    return match
    return 0.0


def follow_match(actual: Any, carried: Any) -> bool:
    """Verify that the observed sprite, not the previous background, followed."""
    h, w = carried.shape[:2]
    if abs(h - actual.shape[0]) > 1 or abs(w - actual.shape[1]) > 1:
        return False
    if min(h, w) >= 10 and actual.shape == carried.shape:
        # On a quad tab the outer half can overlap unrelated neighbouring items.
        core = _centre(actual)
        if np.array_equal(core, _centre(carried)) and _textured(core):
            return True
    return _score(actual, carried) >= .90


def gem_art_matches(actual: Any, expected: Any) -> bool:
    """Match the entire native gem, with separate evidence from its outer rim."""
    from PIL import Image

    if actual.shape != expected.shape or actual.shape != (48, 48, 3):
        return False
    if same_pixels(actual, expected):
        return _textured(expected[1:-1, 1:-1])
    if _score(actual, expected) < .90:
        return False

    def reduced(pixels: Any) -> Any:
        return np.asarray(Image.fromarray(pixels).resize((24, 24), Image.Resampling.BILINEAR))

    def perimeter(pixels: Any) -> Any:
        return np.concatenate((pixels[:5].reshape(-1, 3), pixels[-5:].reshape(-1, 3),
                               pixels[5:-5, :5].reshape(-1, 3), pixels[5:-5, -5:].reshape(-1, 3)))

    # Filter subpixel differences without cropping the borders, then demand a
    # separate native rim match so an intact centre can't hide a replaced edge.
    return (_correlation(reduced(actual), reduced(expected)) >= .90
            and _correlation(perimeter(actual), perimeter(expected)) >= .70)


def art_fits(actual: tuple[int, int], original: tuple[int, int]) -> bool:
    h, w = actual
    oh, ow = original
    return (min(h, w, oh, ow) >= 24 and .65 <= h / oh <= 1.55 and .65 <= w / ow <= 1.55
            and abs(w * oh - h * ow) <= .15 * max(w * oh, h * ow))


def resize_art(original: Any, width: int, height: int) -> Any:
    """Resample item artwork, never empty-slot evidence."""
    if original.shape[:2] == (height, width):
        return original
    from PIL import Image

    return np.asarray(Image.fromarray(original).resize((width, height), Image.Resampling.BILINEAR))


def sprite_matches(observed: Any, original: Any) -> bool:
    """Match artwork across compatible scales."""
    h, w = observed.shape[:2]
    return art_fits((h, w), original.shape[:2]) and follow_match(observed, resize_art(original, w, h))


def locate_sprite(pixels: Any, nominal: Rectangle, original: Any,
                  limit: Rectangle | None = None, *, gem: bool = False) -> Rectangle | None:
    """Measure translation from artwork edges, then verify the complete candidate."""
    w, h = nominal.width, nominal.height
    if not art_fits((h, w), original.shape[:2]):
        return None
    expected = resize_art(original, w, h)
    observed = nominal.crop(pixels)
    matches = gem_art_matches if gem else follow_match
    height, width = pixels.shape[:2]
    left, top = (limit.left, limit.top) if limit else (0, 0)
    right = min(width, limit.left + limit.width) if limit else width
    bottom = min(height, limit.top + limit.height) if limit else height
    nominal_allowed = left <= nominal.left <= right-w and top <= nominal.top <= bottom-h
    if nominal_allowed and same_pixels(observed, expected) and matches(expected, expected):
        return nominal
    radius = min(12, w // 6, h // 6)
    xs = np.arange(max(left, nominal.left-radius), min(right-w, nominal.left+radius) + 1)
    ys = np.arange(max(top, nominal.top-radius), min(bottom-h, nominal.top+radius) + 1)
    xx, yy = np.meshgrid(xs, ys)
    gx, gy = xx.ravel(), yy.ravel()
    if not gx.size:
        return None
    # Each channel can nominate positions. Erased edges are not evidence,
    # but measurable edges that disagree must not be averaged into RGB.
    edge_threshold, minimum_edges = 22, 24
    minimum, margin = .72, .025
    evidence = np.full(gx.size, -np.inf, dtype=np.float32)
    contradicted = np.zeros(gx.size, dtype=bool)
    nominal_fallback = nominal_allowed
    for plane in range(3):
        channel = expected[..., plane]
        gradients = np.subtract(channel[1:-1, 2:], channel[1:-1, :-2], dtype=np.int16)
        edges = abs(gradients) >= edge_threshold
        if gem:
            rim = 5  # Native 48px art; gradient coordinates already omit one border pixel.
            edges[:rim] = edges[-rim:] = False
            edges[:, :rim] = edges[:, -rim:] = False
        y, x = np.nonzero(edges)
        if x.size < minimum_edges:
            continue
        if plane == 0:
            nominal_fallback = False  # Legacy RGB-at-nominal path requires sparse red edges.
        step = (x.size + 319) // 320
        weights = gradients[y[::step], x[::step]].astype(np.float32)
        x, y = x[::step] + 1, y[::step] + 1
        delta = np.subtract(pixels[gy[:, None] + y, gx[:, None] + x + 1, plane],
                            pixels[gy[:, None] + y, gx[:, None] + x - 1, plane], dtype=np.float32)
        norms = np.linalg.norm(delta, axis=1)
        measurable = norms > 0
        if not measurable.any():
            continue
        # Reference thresholds select where to look, not what to ignore in
        # the capture. Only zero energy is missing; preserve sign at any gain.
        scores = (delta @ weights) / np.maximum(norms * np.linalg.norm(weights), 1.)
        contradicted |= measurable & (scores < minimum)
        scores[~measurable] = -np.inf
        peak = scores.max()
        if peak >= minimum:
            scores[scores < peak - margin] = -np.inf
            np.maximum(evidence, scores, out=evidence)
    if nominal_fallback:
        index = (nominal.top - ys[0]) * xs.size + nominal.left - xs[0]
        evidence[index] = max(minimum, evidence[index])

    # Verify each shortlisted pose in RGB. Native-resolution correlation ranks
    # verified poses; the low-pass matcher deliberately accepts small shifts.
    eligible = np.flatnonzero(np.isfinite(evidence))
    verified: list[tuple[float, int]] = []
    for index in eligible:
        x0, y0 = gx[index], gy[index]
        crop = pixels[y0:y0+h, x0:x0+w]
        if matches(crop, expected):
            verified.append((_correlation(crop, expected) if eligible.size > 1 else 1., int(index)))
    if not verified:
        return None
    confidence, best = max(verified, key=lambda hit: (hit[0], evidence[hit[1]]))
    if contradicted[best] or evidence[best] < minimum or any(
        score >= confidence - margin and max(abs(gx[index]-gx[best]), abs(gy[index]-gy[best])) > 2
        for score, index in verified
    ):
        return None
    return nominal.model_copy(update={"left": int(gx[best]), "top": int(gy[best])})


def inventory_cell_art_score(actual: Any, expected: Any) -> float:
    """Native single-cell sprites can change their transparent outer backing."""
    if actual.shape != expected.shape or not all(70 <= side <= 71 for side in actual.shape[:2]):
        return 0.0
    h, w = actual.shape[:2]
    center = np.s_[h//2-24:h//2+24, w//2-24:w//2+24]
    core = _score(actual[center], expected[center])
    # Corroborate the enclosed art with the broad silhouette. A matching
    # centre pasted into a foreign border must not authorize placement.
    return core if core >= .90 and _score(actual, expected) >= .80 else 0.0


def held_evidence(pixels: Any, slot: Rectangle, item: Any) -> tuple[int, float, bool | None]:
    """Return verified sprite scale, visual similarity, and placement feedback."""
    native = slot.crop(pixels)
    h, w = item.shape[:2]
    x, y = slot.center
    if abs(h - slot.height) > 1 or abs(w - slot.width) > 1:
        return 0, 0.0, None
    score = _score(native, item)
    if score < .90:
        score = _stack_score(native, item)
    if score >= .90:
        return 1, score, placement_tint(native)
    if min(h, w) >= 10 and x >= w and y >= h and x + w <= pixels.shape[1] and y + h <= pixels.shape[0]:
        quad = pixels[y-h:y+h, x-w:x+w]
        score = _score(quad, item)
        if score >= .90:
            tint = placement_tint(native)
            return 2, score, placement_tint(quad) if tint is None else tint
    return 0, 0.0, None
