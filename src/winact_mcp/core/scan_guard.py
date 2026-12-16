"""PoE2 copy guards. A hover can hide evidence, never replace its reference."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from itertools import combinations
from typing import Any

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.tooltip import _changed, _changed_lettering, find_tooltip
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


def _textured(crop: Any) -> bool:
    import numpy as np

    # Contrast must span a number of scanlines, not just a bright cursor pixel.
    return any(np.count_nonzero(np.ptp(crop, axis=axis).max(axis=1) >= 24) >= max(3, length // 4)
               for axis, length in enumerate((crop.shape[1], crop.shape[0])))


def _anchors(frame: Frame) -> tuple[list[Rectangle], list[Rectangle]]:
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
    try:
        grid, _ = calibrate(frame.pixels)
    except FrameRefusal:
        pass
    else:
        if grid.center[0] + region.left < window.left + window.width // 2:
            stash = grid
    anchors: list[Rectangle] = []
    parking: list[Rectangle] = []

    def feature(x: int, y: int, w: int, h: int) -> Rectangle | None:
        if stash is not None and x >= 0:
            factor = stash.width / 840
            left = stash.left + round((x - 22) * factor)
            top = stash.top + round((y - 168) * stash.height / 840)
        else:
            factor = scale
            left = window.left - region.left + round(x * scale) + (window.width if x < 0 else 0)
            top = window.top - region.top + round(y * scale)
        width, height = round(w * factor), round(h * factor)
        if (min(width, height) < 2 or min(left, top) < 0
                or left + width > region.width or top + height > region.height):
            return None
        box = Rectangle(left=left, top=top, width=width, height=height)
        return box if _textured(box.crop(frame.pixels)) else None

    # The inventory and stash title plates are non-interactive even with a
    # full tab. Never park on the grid or use the hovered item as a witness.
    for x in (-514, 374):
        title = feature(x, 84, 140, 24)
        if title is not None:
            value = title.crop(frame.pixels).max(axis=2)
            if (value >= 140).mean() > 0.45 and (value < 70).mean() > 0.05:
                parking.append(title)
    anchors.extend(parking)

    # The coloured strip includes the selected tab. The bevels immediately
    # outside the grid stay put across 12x12 and 24x24 item highlights.
    rim = feature(120, 1008, 640, 10)
    if rim is not None or any(box.center[0] + region.left < window.left + window.width // 2 for box in parking):
        crest = feature(384, 18, 120, 32)
        if crest is not None:
            parking.append(crest)
            anchors.append(crest)
        if rim is not None:
            anchors.append(rim)
        for x in range(40, 820, 130):
            tab = feature(x, 130, 130, 34)
            if tab is not None:
                anchors.append(tab)
        for x in (14, 863):
            for y in (174, 914):
                edge = feature(x, y, 9, 86)
                if edge is not None:
                    anchors.append(edge)
    return anchors, parking


def _visible_match(box: Rectangle, card: Rectangle, original: Any, current: Any) -> bool:
    """Don't let a one-pixel overlap exempt the rest of a control."""
    if not box.overlaps(card):
        return _matches(box.crop(current), box.crop(original))
    left = max(0, card.left - box.left)
    top = max(0, card.top - box.top)
    right = card.left + card.width - box.left
    bottom = card.top + card.height - box.top
    new, old = box.crop(current), box.crop(original)
    return (_matches(new[:top], old[:top]) and _matches(new[bottom:], old[bottom:])
            and _matches(new[top:bottom, :left], old[top:bottom, :left])
            and _matches(new[top:bottom, right:], old[top:bottom, right:]))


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


class ScanGuard:
    def __init__(self, op: CheckedAction, primary: Rectangle, extra: list[Rectangle] | None = None) -> None:
        self.op = op
        explicit = (primary, *(extra or ()))
        if len(explicit) > 8 or any(a.overlaps(b) for a, b in combinations(explicit, 2)):
            raise FrameRefusal("invalid_guards")
        for box in explicit:
            box.crop(op.frame.pixels)
        anchors, parking = _anchors(op.frame)
        self.controls: tuple[Rectangle, ...] = (*explicit, *anchors)
        self._parking = (*parking, *explicit)
        self._visible = self.controls
        self._point: Point | None = None
        self._card: tuple[Rectangle, Any] | None = None
        self._baseline = op.frame.pixels

    @property
    def card(self) -> tuple[Rectangle, Any] | None:
        return self._card

    def _capture(self, cursor: Point) -> Any:
        op = self.op
        op.target.check(op.frame, cursor)
        current = op.target.capture(op.frame.region)
        op.target.check(op.frame, cursor)
        if op.target.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        inputs.lease(op.context).check_expiry()
        op.frame.check_age()
        return current

    def _original(self, current: Any, regions: tuple[Rectangle, ...]) -> bool:
        return all(_matches(box.crop(current), box.crop(self.op.frame.pixels)) for box in regions)

    def begin(self, point: Point) -> Any:
        frame = self.op.frame
        self.op.target.check(frame, frame.screen(point))
        if self._point is not None:
            current = self.sample(self._point)
            patch = frame.patch(*point)
            if self._card is not None or not self._original(current, (patch,)):
                self.park()
                current = self._restored((patch,))
            self._baseline = current
        else:
            self._baseline = frame.pixels
        self._point = point
        return self._baseline

    def copy(self, point: Point, before_copy: Callable[[], None], *, repeat: bool) -> None:
        # At the first movement check every original control and the item patch
        # together. During a repeat the patch is highlighted; before_copy checks
        # that highlight and the proved card again before sending any keys.
        regions = self._visible if repeat else (*self.controls, self.op.frame.patch(*point))
        self.op.execute(point, regions, before_copy=before_copy, pixel_match=_matches)

    def sample(self, point: Point) -> Any:
        from winact_mcp.core.scan import _same_card

        frame = self.op.frame
        cursor = frame.screen(point)
        current = self._capture(cursor)
        if self._card is None:
            if self._original(current, self.controls):
                return current
            inputs.sleep(self.op.context, 0.06)
            second = self._capture(cursor)
            bounds = find_tooltip(self._baseline, current, second, point)
            if bounds is None or not _item_panel(bounds.crop(self._baseline), bounds.crop(second)):
                raise FrameRefusal("guard_changed")
            # The continuous title stroke stops just inside the rounded
            # corners. Mask the narrow side trim only for occlusion checks;
            # keep OCR and stability on the detected crop, and require the
            # original unmasked controls again after moving away.
            margin = round(5 * frame.window.bounds.height / 1440)
            left = max(0, bounds.left - margin)
            right = min(frame.region.width, bounds.left + bounds.width + margin)
            self._cover = bounds.model_copy(update={"left": left, "width": right - left})
            visible = tuple(box for box in self.controls if not box.overlaps(self._cover))
            patch = frame.patch(*point)
            witnesses = [box for box in visible if not box.overlaps(patch) and _textured(box.crop(frame.pixels))]
            if not any(not a.overlaps(b) for a, b in combinations(witnesses, 2)):
                raise FrameRefusal("guard_changed")
            if not all(_visible_match(box, self._cover, frame.pixels, current) for box in self.controls):
                raise FrameRefusal("guard_changed")
            self._visible = visible
            self._card = bounds, bounds.crop(second)
            current = second
        bounds, image = self._card
        if (not _same_card(image, bounds.crop(current))
                or not all(_visible_match(box, self._cover, frame.pixels, current) for box in self.controls)):
            raise FrameRefusal("guard_changed")
        return current

    def _restored(self, regions: tuple[Rectangle, ...]) -> Any:
        # Allow the old overlay to fade, but do not wait out a change elsewhere.
        attempts = min(self.op.timeout // 50, 8)
        for attempt in range(attempts + 1):
            current = self._capture(self.op.frame.cursor)
            if not self._original(current, self._visible):
                raise FrameRefusal("guard_changed")
            if self._original(current, regions):
                return current
            if attempt < attempts:
                inputs.sleep(self.op.context, 0.05)
        raise FrameRefusal("guard_changed")

    def park(self) -> None:
        if self._point is None:
            return
        op = self.op
        patch = op.frame.patch(*self._point)
        safe = next((box for box in self._parking
                     if box in self._visible and not box.overlaps(patch)), None)
        if safe is None and self._card is None:
            # Tiny observations can have a single caller-designated control at
            # the cursor already. There's no obscured evidence to recover.
            safe = self._parking[0]
        if safe is None:
            raise FrameRefusal("guard_changed")
        if safe.center != self._point:
            op.execute(safe.center, self._visible, hover=True, pixel_match=_matches)
            op.frame = replace(op.frame, cursor=op.frame.screen(safe.center))
            inputs.sleep(op.context, 0.12)
        if self._card is not None:
            self._restored((*self.controls, patch))
        self._point = None
        self._card = None
        self._visible = self.controls
        self._baseline = op.frame.pixels

    def finish(self, point: Point) -> None:
        self.sample(point)
        if self._card is not None:
            self.park()
