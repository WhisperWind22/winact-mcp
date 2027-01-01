"""PoE2 copy guards. A hover can hide evidence, never replace its reference."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from itertools import combinations
import time
from typing import Any, NoReturn

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.tooltip import (
    _WEAK_CARD_CONTRAST, _changed, _changed_lettering, find_tooltip, probe_tooltip, visible_framed_tooltip,
)
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle


def _matches(current: Any, original: Any) -> bool:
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


def _metrics(index: int, original: Any, current: Any, reason: str) -> dict[str, Any]:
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
        if not _matches(new, old):
            return _metrics(index, old, new, "control_changed")
        if drift is None and not same_pixels(old, new):
            drift = _metrics(index, old, new, "minor_pixel_drift")
    return drift or {}


def _delivery_match(op: CheckedAction, regions: tuple[Rectangle, ...], controls: tuple[Rectangle, ...],
                    tabs: tuple[Rectangle, ...] = (), *, exact: bool = False,
                    warn: Callable[[dict[str, Any]], None] | None = None) -> Callable[[Any, Any], bool]:
    """Use the actual failing crop from FrameTarget.validate, not a later recapture."""
    index = 0

    def match(new: Any, old: Any) -> bool:
        nonlocal index
        box = regions[index]
        index += 1
        if (same_pixels if exact else _matches)(new, old):
            return True
        reason = "active_tab_changed" if box in tabs else "control_changed"
        if box not in controls:
            reason = "item_patch_changed"
        number = controls.index(box) if box in controls else len(controls)
        detail = _metrics(number, old, new, reason)
        if warn is not None:
            warn(detail)
            return True
        op.data.update(detail)
        return False

    return match


def _textured(crop: Any) -> bool:
    import numpy as np

    # Contrast must span a number of scanlines, not just a bright cursor pixel.
    return any(np.count_nonzero(np.ptp(crop, axis=axis).max(axis=1) >= 24) >= max(3, length // 4)
               for axis, length in enumerate((crop.shape[1], crop.shape[0])))


def _anchors(frame: Frame) -> tuple[list[Rectangle], list[Rectangle], tuple[Rectangle, ...], Rectangle | None]:
    """Sample fixed chrome, not the world, item art, cell highlights or key badges.

    PoE panels are pinned to the two window edges and scale with window height.
    Use a 1440-high design space *only* to nominate regions. Require visual
    structure in the observation and revalidate each selected region at delivery.
    """
    window, region = frame.window.bounds, frame.region
    from winact_mcp.extensions.grid_calibration import calibrate

    scale = window.height / 1440
    # Locate stash chrome relative to the actual grid even when the UI
    # scale differs from the window scale. Never infer a stash from a grid
    # on the inventory side. Frames without a lattice still need guards.
    stash = None
    grid: Rectangle | None
    try:
        grid, _ = calibrate(frame.pixels)
    except FrameRefusal:
        grid = None
    else:
        if grid.center[0] + region.left < window.left + window.width // 2:
            stash = grid
    anchors: list[Rectangle] = []
    parking: list[Rectangle] = []

    def feature(x: int, y: int, w: int, h: int, *, strip: bool = False) -> Rectangle | None:
        if stash is not None and x >= 0:
            factor = stash.width / 840
            left = stash.left + round((x - 22) * factor)
            top = stash.top + round((y - 168) * stash.height / 840)
        else:
            factor = scale
            left = window.left - region.left + round(x * scale) + (window.width if x < 0 else 0)
            top = window.top - region.top + round(y * scale)
        width, height = round(w * factor), round(h * factor)
        if strip:
            # A cropped observation can still contain the active tab.
            width = min(region.width, left + width) - max(0, left)
            left = max(0, left)
        if (min(width, height) < 2 or min(left, top) < 0
                or left + width > region.width or top + height > region.height):
            return None
        box = Rectangle(left=left, top=top, width=width, height=height)
        return box if (strip and stash is not None) or _textured(box.crop(frame.pixels)) else None

    # The inventory and stash title plates are non-interactive even with a
    # full tab. Never park on the grid or use the hovered item as a witness.
    for x in (-514, 374):
        title = feature(x, 84, 140, 24)
        if title is not None:
            value = title.crop(frame.pixels).max(axis=2)
            if (value >= 140).mean() > 0.45 and (value < 70).mean() > 0.05:
                parking.append(title)
    anchors.extend(parking)
    if stash is None:
        from winact_mcp.extensions.gem_socket import skills_inventory_guards

        # Broad legacy features also match parts of the scrolling G panel.
        # Only replace them after positive native G+I evidence; the proved
        # header and row become ordinary strict controls throughout delivery.
        if skills := skills_inventory_guards(frame):
            anchors.extend(box for box in skills if box not in anchors)
            return anchors, parking, (), grid

    # The coloured strip includes the selected tab. The bevels immediately
    # outside the grid stay put across 12x12 and 24x24 item highlights.
    # The first pixel on the bevel itself takes the hovered cell's tint.
    rim = feature(120, 1010, 640, 8) if stash is not None else feature(120, 1008, 640, 10)
    tabs: tuple[Rectangle, ...] = ()
    if stash is not None or rim is not None or any(
        box.center[0] + region.left < window.left + window.width // 2 for box in parking
    ):
        crest = feature(384, 18, 120, 32)
        if crest is not None:
            parking.append(crest)
            anchors.append(crest)
        if rim is not None:
            anchors.append(rim)
        # One contiguous strip: no sampling gaps at fractional scale, and two
        # fragments of the same tab must not count as independent witnesses.
        strip = feature(22, 130, 840, 36, strip=True)
        if strip is not None:
            tabs = (strip,)
            anchors.append(strip)
        for x in (14, 864):
            for y in (174, 914):
                edge = feature(x, y, 7, 86)
                if edge is not None:
                    anchors.append(edge)
    return anchors, parking, tabs, grid


def _outside(box: Rectangle, cover: Rectangle) -> tuple[Rectangle, ...]:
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


def _visible_match(box: Rectangle, card: Rectangle, original: Any, current: Any) -> bool:
    """Don't let a one-pixel overlap exempt the rest of a control."""
    return all(_matches(part.crop(current), part.crop(original)) for part in _outside(box, card))


def _highlight(frame: Frame, first: Any, second: Any, point: Point, grid: Rectangle | None) -> Rectangle | None:
    """Only a new, stable rectangular tint surrounding the pointer can hide a control."""
    import numpy as np
    from winact_mcp.core.tooltip import _runs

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
            if grid is None or not _outside(box, grid):
                return box
    return None


def _shortcut_panel(frame: Frame, first: Any, second: Any, point: Point) -> Rectangle | None:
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


def _item_panel(before: Any, after: Any) -> bool:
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


def _card_present(original: Any, card: Any, current: Any) -> bool:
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


def _same_guarded_card(before: Any, after: Any) -> bool:
    """The general hover check allows some dark drift; watch faint strokes as well."""
    from winact_mcp.core.scan import _same_card

    if same_pixels(before, after):
        return True
    if not _same_card(before, after):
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


def _same_copy_ink(before: Any, after: Any) -> bool:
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


def _capture_at(op: CheckedAction, cursor: Point) -> Any:
    op.target.check(op.frame, cursor)
    current = op.target.capture(op.frame.region)
    op.target.check(op.frame, cursor)
    if op.target.cursor() != cursor:
        raise FrameRefusal("cursor_moved")
    inputs.lease(op.context).check_expiry()
    op.frame.check_age()
    return current


def clear_initial_card(op: CheckedAction, explicit: tuple[Rectangle, ...],
                       points: tuple[Point, ...], tracker: ScanGuard | None = None) -> tuple[Rectangle, ...]:
    """Park off a visible card before establishing a new scan's private baseline."""
    import numpy as np

    frame = op.frame
    point = frame.cursor[0] - frame.region.left, frame.cursor[1] - frame.region.top
    card = visible_framed_tooltip(frame.pixels, point)
    if card is None:
        return ()
    controls = tracker.controls if tracker else explicit
    tabs = tracker._tabs if tracker else ()
    parking = tracker._parking if tracker else explicit
    # An explicit guard or active-tab witness must be visible on both sides
    # of the park. Pixels behind the initial card cannot authenticate one.
    protected = (*explicit, *tabs)
    safe = next((box for box in parking if not box.overlaps(card) and box.center != point), None)
    if safe is None or any(box.overlaps(card) for box in protected):
        raise FrameRefusal("tooltip_overlap")
    patches = tuple(frame.patch(*p) for p in points)
    checks = tuple(dict.fromkeys((safe, card, *controls, *patches)))
    op.execute(safe.center, checks, hover=True,
               pixel_match=_delivery_match(op, checks, controls, tabs, exact=True))
    op.frame = replace(frame, cursor=frame.screen(safe.center))
    inputs.sleep(op.context, .12)
    old_card = card.crop(frame.pixels)
    dark = np.broadcast_to(np.uint8(0), old_card.shape)
    attempts = max(2, min(op.timeout // 50, 12))
    def capture() -> Any:
        pixels = _capture_at(op, op.frame.cursor)
        for box in protected:
            old, new = box.crop(frame.pixels), box.crop(pixels)
            if not same_pixels(old, new):
                op.data.update(_metrics(controls.index(box), old, new,
                                        "active_tab_changed" if box in tabs else "control_changed"))
                raise FrameRefusal("guard_changed")
        return pixels

    first = None
    for attempt in range(attempts + 1):
        clean = capture()
        if _card_present(dark, old_card, card.crop(clean)):
            first = None
        else:
            # Check two parked observations and prove the original panel
            # against the now-visible backing, not merely a color change.
            if first is not None and find_tooltip(clean, frame.pixels, frame.pixels, point) == card:
                break
            first = clean
        if attempt == attempts:
            raise FrameRefusal("tooltip_not_cleared")
        inputs.sleep(op.context, .05)

    revealed = replace(op.frame, pixels=clean)
    anchors, _, clean_tabs, clean_grid = _anchors(revealed) if tracker else ([], [], (), None)
    protected = (*protected, *clean_tabs)
    if any(box.overlaps(card) for box in protected):
        raise FrameRefusal("tooltip_overlap")
    covers = [card]
    # A visible initial card may have a directly associated slot tint or
    # shortcut legend. Prove those independently; don't absorb later drift.
    tint = _highlight(revealed, frame.pixels, frame.pixels, point, clean_grid)
    keys = _shortcut_panel(revealed, frame.pixels, frame.pixels, point)
    covers.extend(cover for cover in (tint, keys)
                  if cover is not None and not any(cover.overlaps(box) for box in protected))
    grid = tracker.grid if tracker else None
    for box in dict.fromkeys((*protected, *controls, *anchors, *patches,
                              *(region for region in (grid, clean_grid) if region is not None))):
        parts: tuple[Rectangle, ...] = (box,)
        if box not in protected:
            for cover in covers:
                parts = tuple(piece for part in parts for piece in _outside(part, cover))
        for part in parts:
            original = part.crop(frame.pixels)
            for pixels in (first, clean):
                current = part.crop(pixels)
                if not same_pixels(current, original):
                    op.data.update(_metrics(controls.index(box) if box in controls else len(controls),
                                            original, current,
                                            "active_tab_changed" if box in (*tabs, *clean_tabs)
                                            else "grid_changed" if box in (grid, clean_grid)
                                            else "item_patch_changed" if box in patches else "control_changed"))
                    raise FrameRefusal("guard_changed")
        if box in patches and not same_pixels(box.crop(first), box.crop(clean)):
            raise FrameRefusal("scan_context_changed")
    op.frame = revealed
    return tuple(covers)


class ScanGuard:
    def __init__(self, op: CheckedAction, primary: Rectangle, extra: list[Rectangle] | None = None, *,
                 guard_mode: GuardMode = "strict", require_tooltip_match: bool = True,
                 locked_hover: tuple[Rectangle, ...] = (),
                 locked_item: Callable[[Any], None] | None = None) -> None:
        self.op = op
        self.guard_mode = guard_mode
        self.require_tooltip_match = require_tooltip_match
        self._locked_hover = locked_hover
        self._locked_item = locked_item
        self.explicit = explicit = (primary, *(extra or ()))
        if len(explicit) > 8 or any(a.overlaps(b) for a, b in combinations(explicit, 2)):
            raise FrameRefusal("invalid_guards")
        for box in explicit:
            box.crop(op.frame.pixels)
        self.controls: tuple[Rectangle, ...]
        self._parking: tuple[Rectangle, ...]
        self._tabs: tuple[Rectangle, ...]
        self.grid: Rectangle | None
        if locked_hover:
            self.controls, self._parking, self._tabs, self.grid = locked_hover, (), (), None
        elif guard_mode == "off":
            self.controls, self._parking, self._tabs, self.grid = (), (), (), None
        else:
            anchors, parking, self._tabs, self.grid = _anchors(op.frame)
            self.controls = tuple(dict.fromkeys((*explicit, *anchors)))
            self._parking = (*parking, *explicit)
        self.inventory_reference: Any = None
        self.inventory_candidates: dict[tuple[Rectangle, Rectangle], set[str]] | None = None
        self._native_source: Rectangle | None = None
        self._native_empty: tuple[tuple[int, int, Rectangle], ...] = ()
        self._native_guards: tuple[Rectangle, ...] = ()
        self._reset()

    def bind_inventory_source(self, point: Point, *, footprint: Rectangle | None = None,
                              exclude: tuple[Rectangle, ...] = ()) -> bool:
        """Lend positively identified inventory chrome and empty cells to a strict source read."""
        from winact_mcp.extensions.equipment_templates import empty_backpack_cell
        from winact_mcp.extensions.gem_socket import inventory_title_guard
        from winact_mcp.extensions.inventory_panel import backpack_cells, empty_backpack_cells

        if self.guard_mode != "strict" or self._locked_hover or not self.require_tooltip_match:
            return False
        frame = self.op.frame
        title = inventory_title_guard(frame)
        if title is None:
            return False
        cells = backpack_cells(frame)
        x, y = point
        source = next((box for _, _, box in cells
                       if box.left <= x < box.left + box.width and box.top <= y < box.top + box.height), None)
        if (source is None or footprint is not None and footprint != source
                or empty_backpack_cell(source.crop(frame.pixels))):
            return False
        candidates = empty_backpack_cells(frame, cells, source, exclude)
        # Spread witnesses over the native panel. A tall card can cover its
        # title and an entire side; it must not consume the only two witnesses.
        bands: dict[int, list[Rectangle]] = {}
        for row, _, box in candidates:
            if not any(box.overlaps(control) for control in self.controls):
                bands.setdefault(row, []).append(box)
        self._native_source, self._native_empty = source, candidates
        rows = tuple(bands.values())
        levels = dict.fromkeys((0, len(rows)//2, len(rows)-1)) if rows else ()
        self._native_guards = tuple(dict.fromkeys((
            title, *(box for level in levels for box in (rows[level][0], rows[level][-1])),
        )))
        self.controls = tuple(dict.fromkeys((*self.controls, *self._native_guards)))
        self._parking = tuple(dict.fromkeys((*self._parking, *self._native_guards)))
        self._reset()
        return True

    def suggest_source_relocation(self, current: Any, covers: tuple[Rectangle, ...] = ()) -> None:
        from winact_mcp.extensions.equipment_templates import empty_backpack_cell

        if self._native_source is None:
            return
        source_y = self._native_source.top
        for row, col, cell in self._native_empty:
            if (cell.top > source_y and not any(cell.overlaps(box) for box in covers)
                    and same_pixels(cell.crop(current), cell.crop(self.op.frame.pixels))
                    and empty_backpack_cell(cell.crop(current))):
                from winact_mcp.backends.capture import CaptureRegion

                frame = self.op.frame
                scope = CaptureRegion(*frame.screen((cell.left, cell.top)), cell.width, cell.height)
                if self.op.target.regions_unoccluded(frame, (scope,)):
                    continue
                self.op.data["suggested_relocation"] = {
                    "row": row, "column": col, "region": cell.model_dump(),
                    "next_step": "With an empty cursor, re-observe this lower backpack cell before moving the source there.",
                }
                return

    def _check_native_source(self, current: Any) -> None:
        from winact_mcp.extensions.slot_vision import slot_match

        source = self._native_source
        if source is None:
            return
        covers = (self._card[0],) if self._card is not None else ()
        if any(source.overlaps(box) for box in covers) or not slot_match(
            source.crop(current), source.crop(self.op.frame.pixels),
        ):
            self.suggest_source_relocation(current, covers)
            self._refuse(source, current, "source_unverified", tooltip_evidence="verified" if covers else None)

    def _reset(self) -> None:
        self.inventory_footprint: Rectangle | None = None
        self._visible = self.controls
        self._parts = tuple((box, box) for box in self.controls)
        self._point: Point | None = None
        self._card: tuple[Rectangle, Any] | None = None
        self._highlight: Rectangle | None = None
        self._previous: Any = None
        self._copy_patch: tuple[Rectangle, Any] | None = None
        self._copy_settle_until = 0.0
        self._sampled_tooltip = False
        if self.guard_mode == "relaxed":
            self._warned: set[tuple[int, str]] = set()

    def _warn(self, detail: dict[str, Any]) -> None:
        # Keep one diagnostic per changed region and point, not per clipboard poll.
        key = detail["guard_index"], detail["suspected_reason"]
        if key not in self._warned:
            self._warned.add(key)
            if self._point is not None:
                detail["point"] = self._point
            self.op.data.setdefault("warnings", []).append(detail)

    def _warn_changes(self, current: Any, point: Point) -> None:
        frame = self.op.frame
        regions = (*self.controls, frame.patch(*point))
        match = _delivery_match(self.op, regions, self.controls, self._tabs, warn=self._warn)
        for region in regions:
            match(region.crop(current), region.crop(frame.pixels))

    def stable(self, before: Any, after: Any, reason: str = "item_patch_changed") -> bool:
        """Corroboration may warn about visual drift, never override the chosen mode."""
        if self.guard_mode == "off":
            return True
        if reason == "item_patch_changed" and self._locked_item is not None:
            # Both samples were independently checked against the same clean art.
            return True
        if reason == "tooltip_changed":
            matched = _same_guarded_card(before, after)
        else:
            matched = same_pixels(before, after)
        if not matched and self.guard_mode == "relaxed":
            self._warn(_metrics(len(self.controls), before, after, reason))
            return True
        return matched

    @property
    def card(self) -> tuple[Rectangle, Any] | None:
        return self._card

    def _capture(self, cursor: Point) -> Any:
        if self._native_source is not None:
            from winact_mcp.extensions.transfer_background import check_visibility

            check_visibility(self.op, self.op.frame, (self._native_source, *self._native_guards))
        pixels = _capture_at(self.op, cursor)
        # Bound reads need the whole footprint visible, not only the point
        # patch or the portions left after masking a tooltip or highlight.
        box = self.inventory_footprint
        if box is not None and not same_pixels(box.crop(pixels), box.crop(self.op.frame.pixels)):
            raise FrameRefusal("inventory_inspection_changed")
        # Optional, same-frame links compare the original, unmasked pixels.
        # Drift or an overlay drops only the link, not the independent read.
        if candidates := self.inventory_candidates:
            for bounds in tuple(candidates):
                if any(not same_pixels(region.crop(pixels), region.crop(self.inventory_reference))
                       for region in bounds):
                    del candidates[bounds]
        return pixels

    def _refuse(self, box: Rectangle, current: Any, reason: str = "control_changed", *,
                exposed: Rectangle | None = None, tooltip_evidence: str | None = None) -> NoReturn:
        index = self.controls.index(box) if box in self.controls else len(self.controls)
        if box in self._tabs and reason == "control_changed":
            reason = "active_tab_changed"
        region = exposed or box
        self.op.data.update(_metrics(index, region.crop(self.op.frame.pixels), region.crop(current), reason))
        if exposed is not None:
            self.op.data["guard_evidence"] = "visible_pixels_changed"
        if tooltip_evidence is not None:
            self.op.data["tooltip_evidence"] = tooltip_evidence
        raise FrameRefusal("guard_changed")

    def _changed_control(self, current: Any) -> tuple[Rectangle, Rectangle] | None:
        original = self.op.frame.pixels
        return next(((box, part) for box, part in self._parts
                     if not _matches(part.crop(current), part.crop(original))), None)

    def _refuse_visible(self, changed: tuple[Rectangle, Rectangle], current: Any) -> NoReturn:
        box, exposed = changed
        self._refuse(box, current, exposed=exposed,
                     tooltip_evidence="verified" if self._card is not None else None)

    def _find_card(self, first: Any, second: Any, point: Point,
                   image: tuple[Rectangle, Any] | None = None) -> str:
        original = self.op.frame.pixels
        bounds, status = (image[0], "found") if image else probe_tooltip(original, first, second, point)
        if bounds is None:
            return status
        crop = bounds.crop(second)
        if not _item_panel(bounds.crop(original), crop):
            return "lettering_unverified"
        self._card = bounds, crop
        if self._native_source is not None:
            self.op.data["source_tooltip_bounds"] = bounds.model_dump()
        return "verified"

    def begin(self, point: Point) -> Any:
        frame = self.op.frame
        self.op.target.check(frame, frame.screen(point))
        if self._locked_hover and frame.screen(point) != frame.cursor:
            raise FrameRefusal("cursor_moved")
        self._point = point
        return frame.pixels

    def copy(self, point: Point, before_copy: Callable[[], None], *, repeat: bool) -> None:
        if self._locked_hover:
            self.op.execute(point, self._locked_hover, before_copy=before_copy)
            return
        if self.guard_mode == "off":
            self.op.execute(point, (), before_copy=before_copy)
            return
        # A repeat must also recheck the highlight in before_copy.
        regions = self._visible if repeat else (*self.controls, self.op.frame.patch(*point))
        if self._native_source is not None and not repeat:
            regions = (*regions, self._native_source)
        warn = self._warn if self.guard_mode == "relaxed" else None
        self.op.execute(point, regions, before_copy=before_copy,
                        pixel_match=_delivery_match(self.op, regions, self.controls, self._tabs, warn=warn))
        if self.guard_mode == "strict":
            # The before-copy sample has already proved this hovered patch.
            # Keep it even when the tooltip does not redraw after Ctrl+C.
            patch = self.op.frame.patch(*point)
            self._copy_patch = patch, patch.crop(self._previous)
            self._copy_settle_until = time.monotonic() + .25

    def _check_copy_patch(self, current: Any) -> None:
        if self._copy_patch is None:
            return
        patch, before = self._copy_patch
        latest = patch.crop(current)
        if not same_pixels(latest, before):
            self.op.data.update(_metrics(len(self.controls), before, latest, "item_patch_changed"),
                                guard_evidence="visible_pixels_changed")
            raise FrameRefusal("guard_changed")

    def _mask(self, box: Rectangle, first: Any, second: Any, point: Point) -> None:
        frame = self.op.frame
        covers = []
        evidence = self._find_card(first, second, point) if self._card is None else "verified"
        if self._card is not None:
            bounds, _ = self._card
            # The title stroke stops just inside the rounded side trim.
            margin = round(5 * frame.window.bounds.height / 1440)
            left = max(0, bounds.left - margin)
            right = min(frame.region.width, bounds.left + bounds.width + margin)
            covers.append(bounds.model_copy(update={"left": left, "width": right - left}))
            keys = _shortcut_panel(frame, first, second, point)
            if keys is not None and not any(keys.overlaps(tab) for tab in self._tabs):
                covers.append(keys)
        if self._highlight is None:
            tint = _highlight(frame, first, second, point, self.grid)
            if tint is not None and not any(tint.overlaps(tab) for tab in self._tabs):
                self._highlight = tint
        if self._highlight is not None:
            covers.append(self._highlight)
        if not covers:
            self.op.data["guard_evidence"] = "occlusion_unverified"
            self._check_native_source(second)
            self._refuse(box, first, tooltip_evidence=evidence)
        parts = tuple((control, control) for control in self.controls)
        for cover in covers:
            parts = tuple((control, part) for control, region in parts for part in _outside(region, cover))
        self._parts = parts
        self._visible = tuple(control for control, part in parts if part == control)
        patch = frame.patch(*point)
        witnesses = [control for control, part in parts if not part.overlaps(patch)
                     and (_textured(part.crop(frame.pixels))
                          or part == control and control in self._native_guards)]
        if not self._visible or not any(not a.overlaps(b) for a, b in combinations(witnesses, 2)):
            if self._card is not None:
                self.suggest_source_relocation(second, tuple(covers))
            self._refuse(box, first, "insufficient_witnesses", tooltip_evidence=evidence)
        for pixels in (first, second):
            changed = self._changed_control(pixels)
            if changed is not None:
                self._refuse_visible(changed, pixels)

    def sample(self, point: Point, *, tooltip: bool = False) -> Any:
        cursor = self.op.frame.screen(point)
        if self._locked_hover:
            pixels = _capture_at(self.op, cursor)
            for box in self._locked_hover:
                if not same_pixels(box.crop(pixels), box.crop(self.op.frame.pixels)):
                    self._refuse(box, pixels, "locked_hover_changed")
            if self._locked_item is not None:
                self._locked_item(pixels)
            return pixels
        if self.guard_mode == "off":
            if tooltip:
                return self._capture(cursor)
            self.op.target.validate(self.op.frame, (), (cursor,), cursor, {})
            inputs.lease(self.op.context).check_expiry()
            return None
        current = self._capture(cursor)
        if self.guard_mode == "relaxed":
            self._warn_changes(current, point)
            return current
        self._sampled_tooltip |= tooltip
        self._check_copy_patch(current)
        if self._card is not None and time.monotonic() < self._copy_settle_until:
            bounds, original = self._card
            first = bounds.crop(current)
            if not _same_guarded_card(original, first):
                self._copy_settle_until = 0.0
                # Key release can redraw the same card. Observe only, once
                # per delivered chord, without expanding its exclusion mask.
                changed = self._changed_control(current)
                if changed is not None:
                    self._refuse_visible(changed, current)
                if not _same_copy_ink(original, first):
                    self._refuse(bounds, current, "tooltip_changed")
                for _ in range(3):
                    inputs.sleep(self.op.context, .05)
                    latest = self._capture(cursor)
                    changed = self._changed_control(latest)
                    if changed is not None:
                        self._refuse_visible(changed, latest)
                    self._check_copy_patch(latest)
                    settled = bounds.crop(latest)
                    if not (_same_guarded_card(original, settled) or _same_copy_ink(original, settled)):
                        self._refuse(bounds, latest, "tooltip_changed")
                    if _same_guarded_card(first, settled):
                        self._card = bounds, settled
                        current = latest
                        break
                    first = settled
                else:
                    self._refuse(bounds, latest, "tooltip_changed")
        changed = self._changed_control(current)
        if changed is not None:
            # Tint and tooltip can settle at different times. Never replace
            # previously proved evidence while adding a second exclusion.
            if self._card is not None:
                bounds, image = self._card
                if self._highlight is not None or not _same_guarded_card(image, bounds.crop(current)):
                    self._refuse_visible(changed, current)
            inputs.sleep(self.op.context, 0.06)
            second = self._capture(cursor)
            self._mask(changed[0], current, second, point)
            current = second
        if self._card is not None:
            bounds, image = self._card
            if not _same_guarded_card(image, bounds.crop(current)):
                self._refuse(bounds, current, "tooltip_changed")
        self._check_native_source(current)
        self._previous = current
        return current

    def _restored(self, patch: Rectangle) -> None:
        # Wait only for known occlusions. An unrelated change, including the
        # exposed part of a partially covered tab, is never waited out.
        frame = self.op.frame
        attempts = min(self.op.timeout // 50, 12)
        for attempt in range(attempts + 1):
            current = self._capture(frame.cursor)
            changed = self._changed_control(current)
            if changed is not None:
                self._refuse_visible(changed, current)
            pending = None
            if self._card is not None:
                bounds, card = self._card
                if _card_present(bounds.crop(frame.pixels), card, bounds.crop(current)):
                    pending = bounds, "tooltip_overlap"
            if pending is None and self._highlight is not None:
                tint = self._highlight
                if not _matches(tint.crop(current), tint.crop(frame.pixels)):
                    pending = tint, "hover_highlight"
            if pending is None:
                for box in self.controls:
                    if box not in self._visible and not _matches(box.crop(current), box.crop(frame.pixels)):
                        self._refuse(box, current, exposed=box,
                                     tooltip_evidence="cleared" if self._card is not None else None)
                restored_box = patch
                if self._native_source is not None and not same_pixels(
                    self._native_source.crop(current), self._native_source.crop(frame.pixels),
                ):
                    restored_box = self._native_source
                elif _matches(patch.crop(current), patch.crop(frame.pixels)):
                    if self.grid is not None and not _matches(self.grid.crop(current), self.grid.crop(frame.pixels)):
                        self._refuse(self.grid, current, "grid_changed")
                    return
                if _matches(restored_box.crop(self._previous), restored_box.crop(frame.pixels)):
                    self._refuse(restored_box, current, "item_patch_changed", exposed=restored_box)
                pending = restored_box, "item_patch_changed"
            if attempt == attempts:
                region, reason = pending
                affected = next((box for box in self.controls if box.overlaps(region)
                                 and not _matches(box.crop(current), box.crop(frame.pixels))), region)
                self._refuse(affected, current, reason)
            inputs.sleep(self.op.context, 0.05)

    def park(self) -> None:
        if self._point is None:
            return
        op = self.op
        patch = op.frame.patch(*self._point)
        safe = next((box for box in self._parking if box in self._visible and not box.overlaps(patch)), None)
        if safe is None and self._card is None and self._highlight is None:
            # On a tiny observation the designated parking control can be
            # adjacent to the point, within its 9x9 verification patch.
            safe = self._parking[0]
        if safe is None:
            self._refuse(self._parking[0], self._previous, "tooltip_overlap")
        if safe.center != self._point:
            op.execute(safe.center, self._visible, hover=True,
                       pixel_match=_delivery_match(op, self._visible, self.controls, self._tabs))
            op.frame = replace(op.frame, cursor=op.frame.screen(safe.center))
            inputs.sleep(op.context, 0.12)
        self._restored(patch)
        self._reset()

    def finish(self, point: Point, image: tuple[Rectangle, Any] | None = None) -> None:
        if self._locked_hover:
            # The caller must park and verify the original unhovered scene.
            self.sample(point)
            return
        previous = self._previous
        if self.guard_mode != "strict":
            # No parking, masking or waiting for pixels to be restored. An early
            # sequence lookup failure may have left the original cursor untouched.
            op, frame = self.op, self.op.frame
            if self.guard_mode == "off":
                op.target.validate(frame, (), (frame.screen(point),), frame.cursor, {})
                inputs.lease(op.context).check_expiry()
            else:
                current = self._capture(frame.cursor)
                self._warn_changes(current, point)
                if self.grid is not None:
                    original, latest = self.grid.crop(frame.pixels), self.grid.crop(current)
                    if not _matches(latest, original):
                        self._warn(_metrics(len(self.controls), original, latest, "grid_changed"))
            self._reset()
            return
        if previous is None:
            # The very first clipboard sequence lookup can fail before any
            # movement. Check the untouched context; don't move to the item.
            op, frame = self.op, self.op.frame
            regions = (*self.controls, frame.patch(*point))
            op.target.validate(frame, regions, (frame.screen(point),), frame.cursor, {},
                               pixel_match=_delivery_match(op, regions, self.controls, self._tabs))
            inputs.lease(op.context).check_expiry()
            self._reset()
            return
        current = self.sample(point)
        # A tooltip need not overlap any control. Still wait for it to vanish
        # before accepting this item or starting the next one.
        evidence = self._find_card(previous, current, point, image) if self._card is None else "verified"
        if image is None and self._sampled_tooltip:
            # Distinguish an unreturned crop from a failed guard. Aggregate
            # only sampled tooltip attempts, not reads which skipped images.
            status = "verified_late" if evidence == "verified" else evidence
            missing = self.op.data.setdefault("missing_tooltip_evidence", {})
            missing[status] = missing.get(status, 0) + 1
        if self.grid is not None and self._highlight is None:
            # A tinted border can outlive the card and miss the center patch.
            self._highlight = _highlight(self.op.frame, previous, current, point, self.grid)
        self.park()
