"""Pixel and region evidence for scan guards, without capture or input orchestration."""

from __future__ import annotations

from typing import Any

from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.tooltip import _WEAK_CARD_CONTRAST, _changed, _changed_lettering, _runs
from winact_mcp.state.frames import Frame, Point, Rectangle


def guard_pixels_match(current: Any, original: Any) -> bool:
    """Allow small luminance fluctuations and isolated specks, never strokes."""
    if same_pixels(current, original):
        return True
    changed = _changed(current, original, 3)
    count = int(changed.sum())
    if count > changed.size // 128:
        return False
    return count < 2 or not (
        (changed[1:] & changed[:-1]).any() or (changed[:, 1:] & changed[:, :-1]).any()
        or (changed[1:, 1:] & changed[:-1, :-1]).any() or (changed[1:, :-1] & changed[:-1, 1:]).any()
    )


def guard_metrics(index: int, original: Any, current: Any, reason: str) -> dict[str, Any]:
    changed = _changed(original, current, 0)
    count = int(changed.sum())
    return {"guard_index": index, "changed_pixels": count, "total_pixels": changed.size,
            "changed_ratio": count / changed.size, "suspected_reason": reason,
            "recoverable": reason in {"tooltip_overlap", "hover_highlight", "minor_pixel_drift"}}


def guard_diagnostics(controls: tuple[Rectangle, ...], original: Any, current: Any) -> dict[str, Any]:
    """Describe the first failing control, without retaining pixels or coordinates."""
    drift = None
    for index, box in enumerate(controls):
        old, new = box.crop(original), box.crop(current)
        if not guard_pixels_match(new, old):
            return guard_metrics(index, old, new, "control_changed")
        if drift is None and not same_pixels(old, new):
            drift = guard_metrics(index, old, new, "minor_pixel_drift")
    return drift or {}


def is_textured(crop: Any) -> bool:
    import numpy as np

    # Contrast must span a number of scanlines, not just a bright cursor pixel.
    return any(np.count_nonzero(np.ptp(crop, axis=axis).max(axis=1) >= 24) >= max(3, length // 4)
               for axis, length in enumerate((crop.shape[1], crop.shape[0])))


def uncovered_parts(box: Rectangle, cover: Rectangle) -> tuple[Rectangle, ...]:
    if not box.overlaps(cover):
        return (box,)
    x, y = box.left, box.top
    end, bottom = x + box.width, y + box.height
    top = max(y, cover.top)
    stop = min(bottom, cover.top + cover.height)
    right = cover.left + cover.width
    parts = ((x, y, box.width, top - y), (x, stop, box.width, bottom - stop),
             (x, top, cover.left - x, stop - top), (right, top, end - right, stop - top))
    return tuple(Rectangle(left=lft, top=t, width=w, height=h) for lft, t, w, h in parts if w > 0 and h > 0)


def visible_pixels_match(box: Rectangle, card: Rectangle, original: Any, current: Any) -> bool:
    """Don't let a one-pixel overlap exempt the rest of a control."""
    return all(guard_pixels_match(part.crop(current), part.crop(original)) for part in uncovered_parts(box, card))


def hover_highlight(frame: Frame, first: Any, second: Any, point: Point, grid: Rectangle | None) -> Rectangle | None:
    """Only a new, stable rectangular tint surrounding the pointer can hide a control."""
    import numpy as np

    x, y = point
    pitch = max(7, round(frame.window.bounds.height * 70 / 1440))
    left, top = max(0, x - 2 * pitch), max(0, y - 4 * pitch)
    area = np.s_[top:y + 4 * pitch + 1, left:x + 2 * pitch + 1]
    delta = np.subtract(second[area], frame.pixels[area], dtype=np.int16)
    tint = (np.ptp(delta, axis=2) >= 12) & ~_changed(first[area], second[area], 3)
    minimum = max(4, pitch // 4)
    # Require coherent rows and columns. Isolated strokes and replacement
    # art are not hover evidence. Never expand past the observed tint.
    for x0, x1 in _runs(tint.sum(axis=0) >= minimum, minimum):
        if not x0 <= x - left < x1 or x1 - x0 > 2 * pitch + 2:
            continue
        for y0, y1 in _runs(tint[:, x0:x1].mean(axis=1) >= .5, minimum):
            if not y0 <= y - top < y1 or y1 - y0 > 4 * pitch + 2:
                continue
            if tint[y0:y1, x0:x1].mean() < .7:
                continue
            colors = delta[y0:y1, x0:x1]
            if np.bincount(colors.argmax(axis=2).ravel()).max() < .7 * (x1 - x0) * (y1 - y0):
                continue
            box = Rectangle(left=left + x0, top=top + y0, width=x1 - x0, height=y1 - y0)
            if grid is None or not uncovered_parts(box, grid):
                return box
    return None


def shortcut_panel(frame: Frame, first: Any, second: Any, point: Point) -> Rectangle | None:
    """Recognize the separate stack of aligned bronze keycaps beside the item."""
    import numpy as np

    scale = frame.window.bounds.height / 1440
    x, y = point
    if scale < .4:
        return None
    # The first key starts just beyond the right side of the hovered item.
    # Require stable newly drawn caps, not just darkening. Stackable
    # currency can show just two rows, with a wider transfer shortcut.
    for offset in (35, 70):
        left, top = x + round(offset * scale), y
        width, height = round(224 * scale), round(88 * scale)
        if left + width > frame.region.width or top + height > frame.region.height:
            continue
        keys = Rectangle(left=left, top=top, width=width, height=height)
        badges = keys.crop(second)[:, :round(41 * scale)]
        # The translucent gaps between caps show animated scenery. Count
        # only newly drawn bronze pixels stable in both hover samples.
        r, g, b = np.moveaxis(badges.astype(np.int16), -1, 0)
        bronze = (r >= 80) & (r > g) & (g - b >= 12) & (r - b < 80)
        bronze &= _changed(keys.crop(frame.pixels)[:, :badges.shape[1]], badges, 8)
        bronze &= ~_changed(keys.crop(first)[:, :badges.shape[1]], badges, 3)
        rows = np.array_split(bronze, 3)
        if not all(.23 < row.mean() < .9 for row in rows[:2]):
            continue
        if .23 < rows[2].mean() < .9:
            return keys
        # The shorter panel has a wider second row. Bound it by the
        # scaled key legend, not by motion in the scenery beyond the grid.
        if rows[2].mean() > .05:
            continue
        bottom = top + round(58 * scale)
        right = min(frame.region.width, left + round(266 * scale))
        strip = np.s_[top + round(29 * scale):bottom, left:right]
        changed = _changed(frame.pixels[strip], second[strip], 3)
        if changed.mean() > .65 and (second[strip].max(axis=2) < 60).mean() > .55:
            return Rectangle(left=left, top=top, width=right - left, height=bottom - top)
    return None


def has_item_lettering(before: Any, after: Any) -> bool:
    # find_tooltip also recognizes plain rectangular popups. Those are not
    # sufficient evidence for masking a control: require new lettering over
    # a dark panel, in both its heading and its body. No OCR is required.
    value = after.max(axis=2)
    if (value <= 40).mean() < 0.55:
        return False
    split = min(64, len(value) // 2)
    changed = _changed(before, after, 16)
    return (_changed_lettering(value[:split], changed[:split])
            and _changed_lettering(value[split:], changed[split:]))


def card_present(original: Any, card: Any, current: Any) -> bool:
    """Track newly lit lettering through a fade even after the dark panel is gone."""
    if same_pixels(original, current):
        return False
    glyphs = (card.max(axis=2) > 90) & _changed(original, card, 16)
    # A side card may cover mostly animated scenery. Difference from the
    # original alone is not evidence the letters survived parking. Require
    # the strokes to remain bright and close to their observed colour.
    changed = _changed(original, current, 6)
    remaining = glyphs & changed
    threshold = glyphs.sum() // 3
    if remaining.sum() > threshold:
        lit = (current.max(axis=2) > 60) & ~_changed(card, current, 48)
        if (remaining & lit).sum() > threshold:
            return True
    if card.shape[1] < 2:
        return False
    weak = _weak_strokes(card) & _changed(original, card, 16)
    surviving = weak & changed & _weak_strokes(current)
    return bool((surviving & ~_changed(card, current, 18)).sum() >= max(8, int(weak.sum()) // 3))


def same_card(before: Any, after: Any) -> bool:
    """Allow low-contrast animation without accepting changed text strokes."""
    import numpy as np

    if same_pixels(before, after):
        return True
    # Translucent glyphs also pick up background animation. A change to
    # even one high-contrast stroke must still invalidate the sample.
    changed = _changed(before, after, 24)
    if changed.mean() > 0.01:
        return False
    # Rounded gold trim is translucent over the animated world. Restrict
    # the glyph check to the interior, retaining the global change limit.
    if min(changed.shape) >= 96:
        changed[:, :5] = changed[:, -5:] = False
    return not (np.any(before[changed] >= 70) or np.any(after[changed] >= 70))


def same_guarded_card(before: Any, after: Any) -> bool:
    """The general hover check allows some dark drift; watch faint strokes as well."""
    if same_pixels(before, after):
        return True
    if not same_card(before, after):
        return False
    # Small contrast against a dark backing can still be OCR-visible ink.
    # Do not accept a stroke disappearing just because neither version is bright.
    # The weak OCR pass can see ink near the sides of body rows. Checking
    # these pixels does not make them eligible to mask an obscured control.
    changed = _changed(before, after, 6)
    return not changed.any() or not (
        _changed_weak_stroke(before, changed) or _changed_weak_stroke(after, changed)
    )


def _weak_strokes(rgb: Any, gain: float = 1.0) -> Any:
    import numpy as np

    value = rgb.max(axis=2).astype(np.int16)
    # Use the recognizer's contrast cutoff, not an absolute brightness
    # floor: a stroke at 28 against a backing of 2 is readable ink.
    floor = np.median(value, axis=1).astype(np.int16)[:, None]
    return (floor <= 40 * gain) & (value - floor > _WEAK_CARD_CONTRAST * gain) & (value < 70 * gain)


def _changed_weak_stroke(rgb: Any, changed: Any) -> bool:
    return changed.shape[1] >= 2 and bool((changed & _weak_strokes(rgb)).any())


def same_copy_ink(before: Any, after: Any) -> bool:
    """Recognize a change in brightness, not a different title or line."""
    import numpy as np

    if min(before.shape[:2]) < 24:
        return False
    interior = np.s_[2:-2, 5:-5]
    old = before[interior].max(axis=2)
    new = after[interior].max(axis=2)
    lit = old >= 90
    if np.count_nonzero(lit) < 32:
        return False
    gain = float(np.median(new[lit] / old[lit]))
    if not .8 <= gain <= 1.25:
        return False
    # Check every channel, including dim coloured glyphs. Luminance alone
    # could classify a change in the modifier color as harmless lighting.
    delta = np.abs(before * gain - after).max(axis=2)
    if (delta[interior] > 16).any():
        return False
    # A small residual can erase the entire contrast that made faint ink
    # readable. Compare its support after accounting for uniform lighting.
    weak = _weak_strokes(before)
    if (weak != _weak_strokes(after, gain)).any():
        return False
    return not (weak & (delta > 8)).any()
