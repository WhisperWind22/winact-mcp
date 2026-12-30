"""Pixel-only hover evidence and labelled sheets; no capture or input dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

from winact_mcp.state.frames import Rectangle

_MIN_WIDTH, _MIN_HEIGHT = 8, 6
_MAX_WIDTH, _MAX_HEIGHT = 1536, 1536
_MAX_PLAIN_WIDTH = 1024
_MAX_GAP = 96
_WEAK_CARD_CONTRAST = 20


def _changed(a: Any, b: Any, tolerance: int) -> Any:
    import numpy as np

    changed = np.zeros(a.shape[:2], dtype=bool)
    # Widen before subtracting uint8; reuse one plane rather than two RGB copies.
    delta = np.empty(changed.shape, dtype=np.int16)
    for channel in range(3):
        np.subtract(a[..., channel], b[..., channel], dtype=np.int16, out=delta)
        np.abs(delta, out=delta)
        changed |= delta > tolerance
    return changed


def _runs(occupied: Any, minimum: int) -> Iterator[tuple[int, int]]:
    import numpy as np

    transitions = np.flatnonzero(np.diff(occupied, prepend=False, append=False))
    for start, stop in transitions.reshape(-1, 2):
        if stop - start >= minimum:
            yield int(start), int(stop)


def _panels(mask: Any) -> Iterator[tuple[int, int, int, int]]:
    # Require a 3x3 core to prevent isolated pixels from joining panels. Split
    # at blank rows and columns, then restore the single eroded pixel per side.
    rows = mask[:-2] & mask[1:-1] & mask[2:]
    core = rows[:, :-2] & rows[:, 1:-1] & rows[:, 2:]
    for y, end in _runs(core.any(axis=1), _MIN_HEIGHT - 2):
        for left, right in _runs(core[y:end].any(axis=0), _MIN_WIDTH - 2):
            for top, bottom in _runs(core[y:end, left:right].any(axis=1), _MIN_HEIGHT - 2):
                yield left, y + top, right + 2, y + bottom + 2


def _edges(image: Any, left: int, top: int, right: int, bottom: int) -> Iterator[bool]:
    # A disappearing tooltip also leaves a stable difference. Look for straight,
    # contrasting edges in the *new* image, not just edges in the difference.
    def visible(inner: Any, outer: Any) -> bool:
        color = inner.mean(axis=0)
        return bool(abs(color - outer.mean(axis=0)).max() >= 12 and abs(inner - color).mean() <= 32)

    if left:
        yield visible(image[top:bottom, left], image[top:bottom, left - 1])
    if right < image.shape[1]:
        yield visible(image[top:bottom, right - 1], image[top:bottom, right])
    if top:
        yield visible(image[top, left:right], image[top - 1, left:right])
    if bottom < image.shape[0]:
        yield visible(image[bottom - 1, left:right], image[bottom, left:right])


def _near(bounds: Rectangle, point: tuple[int, int], gap: int) -> bool:
    x, y = point
    distance = max(bounds.left - x, x - bounds.left - bounds.width + 1,
                   bounds.top - y, y - bounds.top - bounds.height + 1)
    return 0 < distance <= gap


def _changed_lettering(value: Any, changed: Any) -> bool:
    """Require several rows of newly lit glyphs, not just a changing background."""
    import numpy as np

    lit = (value > 90) & changed
    return bool(np.count_nonzero(lit.sum(axis=1) >= max(4, value.shape[1] // 100)) >= 4)


def _framed_panels(baseline: Any, image: Any, new: Any, unstable: Any, point: tuple[int, int],
                   origin: tuple[int, int], max_area: float) -> Iterator[Rectangle]:
    """Find a bright continuous header above a dark, text-bearing translucent panel.

    Use the footer transition rather than the changed-pixel bounding box: two
    successive cards can overlap and share most of their background and trim.
    """
    import numpy as np

    x0, y0 = origin
    min_width, min_height = 128, 96
    # Sample columns first. A full-width stroke must cross every eighth column.
    bright = image[:, ::8].max(axis=2) > 80
    for step in (1, 2, 4, 8):
        bright = bright[:, :-step] & bright[:, step:]
    for top in np.flatnonzero(bright.any(axis=1)).tolist():
        if top + min_height >= len(image):
            break
        for left, right in _runs(image[top].max(axis=1) > 80, min_width):
            # A bright patch of scenery can join the top stroke and make
            # the card appear wider from frame to frame. Bound the stroke
            # by the dark backing below it before checking for motion.
            if right - left > _MAX_WIDTH or max(left + x0 - point[0], point[0] - right - x0 + 1) > _MAX_GAP:
                continue
            backing = image[top + 8:top + min_height, left:right].max(axis=2)
            columns = np.flatnonzero((backing < 62).mean(axis=0) > .55)
            if not columns.size:
                continue
            right = left + int(columns[-1]) + 1
            left += int(columns[0])
            width = right - left
            if width < min_width:
                continue
            if unstable[top, left + 5:right - 5].mean() > 0.01:
                continue
            # A revealed grid border above the card can share its footer.
            # Exclude bright scenery between that border and the title.
            if (image[top + 6:top + 25, left:right].max(axis=2) > 95).mean() > 0.35:
                continue
            if (top and (image[top - 1, left:right].max(axis=1) > 80).mean() > 0.85
                    and (new[top - 1, left:right].mean() > 0.1 or new[top, left:right].mean() < 0.75)):
                continue
            header = new[top:top + 64, left:right]
            # A second item often reuses the entire title bar. Its name and
            # stats must both change before reusing the same panel geometry.
            title = image[top + 8:top + 64, left:right].max(axis=2)
            if not (title >= 90).any():
                continue
            changed_title = _changed_lettering(title, header[8:])
            if header.mean() < 0.15 and not changed_title:
                continue
            # A header separator is not a footer. Require a dark run, then a
            # sharp edge across most of the width below the text.
            stop = min(len(image), top + _MAX_HEIGHT + 1, top + int(max_area / width) + 1)
            if stop <= top + min_height:
                continue
            value = image[top:stop, left:right].max(axis=2)
            dark = (value <= 18).mean(axis=1)
            stripe = dark > 0.85
            edges = np.flatnonzero(stripe[:-3] & stripe[1:-2] & stripe[2:-1] & (dark[3:] < 0.44)) + 3
            heights = edges[edges >= min_height]
            h = int(heights[0]) if heights.size else 0
            # A translucent card dims the underlying grid. Its footer is
            # where the scene returns, not necessarily the first bright rule
            # (e.g. a tab label visible through the middle of the panel).
            def revealed(edge: int) -> bool:
                rows = np.s_[top + edge:top + edge + 5, left:right]
                return bool(_changed(baseline[rows], image[rows], 6).mean() <= .75)

            if not left <= point[0] - x0 < right or h < 160 or not revealed(h):
                original = baseline[top:stop, left:right].max(axis=2)
                dim = (original.astype(np.int16) - value > 4).mean(axis=1)
                # The shortcut badges can cover part of the returning grid.
                # Require a sustained step across the edge, not an isolated
                # bright row or a gap between two lines of text.
                returns = np.flatnonzero((dim[:-1] - dim[1:] > .33) & (dim[:-1] > .55)) + 1
                for edge in returns[returns >= min_height]:
                    if edge + 5 > len(dim):
                        continue
                    below = dim[edge:edge + 5].mean()
                    if below >= .56 or dim[edge-3:edge].mean() - below <= .35:
                        continue
                    # A bright line of text also ends the dimming, but does
                    # not reveal the original pixels. Allow shortcut badges
                    # and animated scenery to obscure part of the footer.
                    if revealed(int(edge)):
                        h = int(edge)
                        break
            if not h:
                continue
            # An unchanged tab underline can borrow a new panel's footer.
            # A new full-width stroke through the title is the actual rim.
            if header[0].mean() < 0.1 and (
                (header[1:] & (value[1:64] > 80)).mean(axis=1) > 0.75
            ).any():
                continue
            box = Rectangle(left=left + x0, top=top + y0, width=width, height=h)
            if not _near(box, point, 160):
                continue
            body = value[64:h]
            if (body <= 32).mean() < 0.65 or ((body > 90).mean(axis=1) > 0.03).sum() < 8:
                continue
            area = np.s_[top:top + h, left:right]
            # Through the dark body the animated world can vary by more
            # than six levels. Distinguish that from changing lettering.
            moving = unstable[area][:, 5:-5]
            if moving.mean() > .01 and (moving & (value[:h, 5:-5] >= 90)).mean() > .001:
                continue
            if new[area].mean() < 0.12 and not (
                changed_title and _changed_lettering(body, new[top + 64:top + h, left:right])
            ):
                continue
            yield box


def visible_framed_tooltip(image: Any, point: tuple[int, int]) -> Rectangle | None:
    """Nominate an already visible card, not evidence of a hover transition."""
    import numpy as np

    shape = image.shape[:2]
    height, width = shape
    x, y = point
    if not (0 <= x < width and 0 <= y < height and width >= 128 and height >= 96):
        return None
    # The static nomination still requires a framed, dark, lettered panel
    # adjacent to the observed cursor. It must subsequently prove removal.
    new = np.broadcast_to(True, shape)
    unstable = np.broadcast_to(False, shape)
    cards = _framed_panels(image, image, new, unstable, point, (0, 0), .4 * width * height)
    first = next(cards, None)
    if first is None:
        return None
    for card in cards:
        if (first.left <= card.left and card.left + card.width <= first.left + first.width
                and card.top < first.top + first.height):
            continue
        return None
    return first


def _matches_hovered_icon(image: Any, icon: Any, x: int, y: int) -> bool:
    """Find the same thumbnail at the pointer, allowing inventory icon scaling."""
    import numpy as np

    size = len(icon)
    fraction = np.linspace(-.39, .39, 9)
    offset = np.rint(fraction * size + (size - 1) / 2).astype(int)
    template = icon[offset[:, None], offset]
    contrast = np.abs(template - template.mean(axis=(0, 1))).mean()
    if contrast < 24:
        return False
    for scale in (1.5, 1.75, 1.25, 2, 1):
        offset = np.rint(fraction * size * scale).astype(int)
        step = max(2, size // 8)
        radius = int(size * scale / 2 / step)
        centers = np.arange(-radius, radius + 1) * step
        xs, ys = x + centers, y + centers
        xs = xs[(xs >= offset[-1]) & (xs < image.shape[1] - offset[-1])]
        ys = ys[(ys >= offset[-1]) & (ys < image.shape[0] - offset[-1])]
        if not xs.size or not ys.size:
            continue
        patch = image[ys[:, None, None, None] + offset[None, None, :, None],
                      xs[None, :, None, None] + offset[None, None, None, :]]
        error = np.abs(np.subtract(patch, template, dtype=np.int16)).mean(axis=(2, 3, 4))
        if (error < min(25, .6 * contrast)).any():
            return True
    return False


def _dark_rim_cards(baseline: Any, image: Any, new: Any, unstable: Any, point: tuple[int, int],
                    origin: tuple[int, int], max_area: float) -> Iterator[Rectangle]:
    """Recognize a translucent hover card by its new rim, text, and matching item icon."""
    import numpy as np

    x0, y0 = origin
    x, y = point[0] - x0, point[1] - y0
    value = image.max(axis=2).astype(np.int16)
    height, width = value.shape
    # This style starts just to the left of the pointer, above or below it.
    # Use directional edges in the new image; a vanished popup may merge
    # with it in the difference mask, especially over the same inventory tab.
    min_width, min_height = 128, 80
    seed = x + min_width // 2
    if seed >= width:
        return
    tops = np.flatnonzero(value[:-1, seed] - value[1:, seed] > 6) + 1
    for raw_top in tops:
        top = int(raw_top)
        if not y - _MAX_HEIGHT - _MAX_GAP <= top <= y + _MAX_GAP:
            continue
        for a, b in _runs(value[top - 1] - value[top] > 6, min_width):
            w = b - a
            if abs(a - x) > 8 or w > _MAX_PLAIN_WIDTH or b + 4 >= width or a < 4:
                continue
            if unstable[top - 1:top + 2, a:b].mean() > .01 or new[top:top + 2, a:b].mean() < .5:
                continue
            stop = min(height, top + _MAX_HEIGHT + 1, top + int(max_area / w) + 1)
            if top <= y:
                stop = min(stop, y + 1)
            if stop <= top + min_height:
                continue
            drops = value[top:stop, a + 4:b - 4]
            motion = unstable[top:stop, a + 4:b - 4]
            exits = (((drops[1:] - drops[:-1]) > 6) & ~motion[1:] & ~motion[:-1]).mean(axis=1) > .7
            for end, _ in _runs(exits, 1):
                bottom = top + end + 1
                if bottom - top < min_height or not (bottom <= y or top > y):
                    continue
                # Corner antialiasing can shorten the top stroke. Locate
                # the actual sides and require them to stop at the footer.
                sides = []
                for edge, direction in ((a, 1), (b, -1)):
                    strip = value[top:min(height, bottom + 10), edge - 4:edge + 4]
                    step = ((strip[:, :-1] - strip[:, 1:]) * direction) > 6
                    motion = unstable[top:min(height, bottom + 10), edge - 4:edge + 4]
                    step &= ~motion[:, :-1] & ~motion[:, 1:]
                    coverage = step[:bottom - top].mean(axis=0)
                    best = int(coverage.argmax())
                    if coverage[best] < .6:
                        # An antialiased rim can split the same directed drop
                        # over two columns, especially against a dark world.
                        rgb = image[top:min(height, bottom + 10), edge - 4:edge + 4]
                        delta = np.subtract(rgb[:, :-2], rgb[:, 2:], dtype=np.int16)
                        wide = ((delta * direction).max(axis=2) > 6) & ~motion[:, :-2] & ~motion[:, 2:]
                        support = wide[:bottom - top].mean(axis=0)
                        pair = int(support.argmax())
                        if support[pair] < .6 or (bottom + 10 <= height and wide[-10:, pair].mean() > .45):
                            break
                        best = pair + int(coverage[pair + 1] > coverage[pair])
                    if bottom + 10 <= height and step[-10:, best].mean() > .45:
                        break
                    sides.append(edge - 3 + best)
                if len(sides) != 2:
                    continue
                left, right = sides
                box = Rectangle(left=left + x0, top=top + y0, width=right - left, height=bottom - top)
                if not _near(box, point, _MAX_GAP) or box.width * box.height > max_area:
                    continue
                footprint = np.s_[top:bottom, left:right]
                card = value[footprint]
                moving = unstable[footprint]
                if (card <= 80).mean() < .55 or (moving & (card >= 90)).mean() > .001:
                    continue
                old = baseline[footprint].max(axis=2)
                ink = new[footprint] & (card - old > 16)
                for iy in range(3, 15):
                    for ix, end_x in _runs(card[iy, :96] > 85, 24):
                        size = end_x - ix
                        if not 3 <= ix <= 14 or size > 80 or iy + size >= len(card) - 4:
                            continue
                        # Fractional UI scaling can round the two axes differently.
                        footer = next((row for row in (iy + size - 1, iy + size - 2, iy + size)
                                       if (card[row, ix:end_x] > 85).mean() >= .75), None)
                        if footer is None or min((card[iy:footer + 1, ix] > 85).mean(),
                                                 (card[iy:footer + 1, end_x - 1] > 85).mean()) < .75:
                            continue
                        title = np.s_[iy:footer + 1, end_x + 3:-3]
                        body = np.s_[footer + 1:len(card) - 3, 3:-3]
                        side = min(footer - iy - 1, size - 2)
                        icon_area = np.s_[iy + 1:iy + 1 + side, ix + 1:ix + 1 + side]
                        if (moving[icon_area].mean() <= .01 and _changed_lettering(card[title], ink[title])
                                and _changed_lettering(card[body], ink[body])
                                and _matches_hovered_icon(image, image[footprint][icon_area], x, y)
                                and _matches_hovered_icon(baseline, image[footprint][icon_area], x, y)):
                            yield box
                            break
                    else:
                        continue
                    break


TooltipStatus = Literal["invalid_samples", "unchanged", "unstable", "geometry_unverified", "ambiguous", "found"]


def find_tooltip(baseline: Any, first: Any, second: Any, point: tuple[int, int],
                 *, dark_rim: bool = False) -> Rectangle | None:
    return probe_tooltip(baseline, first, second, point, dark_rim=dark_rim)[0]


def probe_tooltip(baseline: Any, first: Any, second: Any, point: tuple[int, int],
                  *, dark_rim: bool = False) -> tuple[Rectangle | None, TooltipStatus]:
    """Find one new, stable panel around the pointer in observe pixels.

    Inputs are aligned HxWx3 uint8 frames. Only 8x6 through 1024x1536 panels
    (up to 1536 wide with a verified decorated header and body)
    within 96 px (160 vertically for decorated cards) and covering at most
    40% of the observation qualify. The opt-in dark-rim fallback additionally
    looks for a thumbnail matching the hovered item. This is not OCR: a
    visually identical new popup cannot be distinguished by role.
    """
    import numpy as np

    if (baseline.ndim != 3 or baseline.shape[2] != 3
            or any(a.shape != baseline.shape or a.dtype != np.uint8 for a in (baseline, first, second))):
        return None, "invalid_samples"
    height, width = baseline.shape[:2]
    x, y = point
    if not (0 <= x < width and 0 <= y < height):
        return None, "invalid_samples"

    # One extra pixel on each side prevents a larger change from being cut to fit.
    dx, dy = _MAX_WIDTH + _MAX_GAP + 1, _MAX_HEIGHT + 160 + 1
    x0, y0 = max(0, x - dx), max(0, y - dy)
    area = np.s_[y0:y + dy + 1, x0:x + dx + 1]
    new = _changed(baseline[area], second[area], 16)
    if not new.any():
        return None, "unchanged"
    unstable = _changed(first[area], second[area], 6)
    new &= ~unstable
    if not new.any():
        return None, "unstable"
    result = None
    for card in _framed_panels(baseline[area], second[area], new, unstable, point,
                               (x0, y0), 0.4 * width * height):
        if result is not None:
            # A stat underline can borrow a distant grid edge as its footer.
            # If its entire header stroke is inside the first card, it is
            # not a separate panel, even when the inferred footer is outside.
            if (result.left <= card.left and result.left + result.width >= card.left + card.width
                    and card.top < result.top + result.height):
                continue
            return None, "ambiguous"
        result = card
    decorated = result is not None
    for x1, t, r, b in _panels(new):
        w, h = r - x1, b - t
        if w > _MAX_PLAIN_WIDTH or h > _MAX_HEIGHT or w * h > 0.4 * width * height:
            continue
        left, top, right, bottom = x1 + x0, t + y0, r + x0, b + y0
        candidate = Rectangle(left=left, top=top, width=w, height=h)
        if not _near(candidate, point, _MAX_GAP):
            continue
        if result and (result.left <= left and result.top <= top
                       and right <= result.left + result.width and bottom <= result.top + result.height):
            continue
        # Rounded corners shorten the top stroke relative to the panel body.
        if (result and result.top == top and result.height == h
                and abs(left - result.left) <= 8 and abs(right - result.left - result.width) <= 8):
            continue
        # Small hotkey badges beside the pointer are not competing cards.
        if decorated and w < 128 and h < 96:
            continue
        if new[t:b, x1:r].mean() < 0.7 or unstable[t:b, x1:r].mean() > 0.01:
            continue
        bounds = left, top, right, bottom
        if not all(_edges(first, *bounds)) or not all(_edges(second, *bounds)):
            continue
        if sum(not edge for edge in _edges(baseline, *bounds)) < 2:
            continue
        if result is not None:
            return None, "ambiguous"
        result = candidate
    if dark_rim and (result is None or max(result.width, result.height) <= 80):
        for card in _dark_rim_cards(baseline[area], second[area], new, unstable, point,
                                    (x0, y0), .4 * width * height):
            # The plain detector may find only the thumbnail below the cursor.
            if result is None or (max(result.width, result.height) <= 80
                                  and 3 <= result.left - card.left <= 14
                                  and 3 <= result.top - card.top <= 14):
                result = card
            elif (abs(card.left - result.left) > 2 or abs(card.top - result.top) > 2
                  or abs(card.width - result.width) > 2 or abs(card.height - result.height) > 2):
                return None, "ambiguous"
    return (result, "found") if result is not None else (None, "geometry_unverified")


def contact_sheet(entries: list[tuple[str, Any | None]], columns: int) -> Any:
    """Tile 1–50 labelled RGB crops in order, never substituting a source frame.

    Accept 1–5 columns and 1–32 printable ASCII characters per ID. None keeps
    its labelled slot. Crops shrink proportionally, never enlarge; the RGB
    uint8 output is at most 2000x4096 pixels including headers and padding.
    """
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    if not 1 <= len(entries) <= 50 or not 1 <= columns <= 5:
        raise ValueError("invalid_sheet_size")
    font = ImageFont.load_default()
    columns = min(columns, len(entries))
    rows = (len(entries) + columns - 1) // columns
    header = 24
    width, height = 100, 32
    for label, crop in entries:
        if not (1 <= len(label) <= 32 and label.isascii() and label.isprintable() and label.strip()):
            raise ValueError("invalid_sheet_id")
        width = max(width, int(font.getbbox(label)[2]))
        if crop is not None:
            if crop.ndim != 3 or crop.shape[2] != 3 or crop.dtype != np.uint8 or not crop.size:
                raise ValueError("invalid_sheet_crop")
            height, width = max(height, crop.shape[0]), max(width, crop.shape[1])
    cell_width = min(width + 8, 400)
    cell_height = min(height + header + 4, 512, 4096 // rows)
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)
    for i, (label, crop) in enumerate(entries):
        x, y = (i % columns) * cell_width, (i // columns) * cell_height
        draw.rectangle((x, y, x + cell_width - 1, y + header - 1), fill=(48, 48, 48))
        draw.text((x + 4, y + 4), label, fill="white", font=font)
        if crop is None:
            draw.text((x + 4, y + header + 4), "No image", fill=(180, 180, 180), font=font)
            continue
        image = Image.fromarray(crop)
        image.thumbnail((cell_width - 8, cell_height - header - 4), Image.Resampling.LANCZOS)
        sheet.paste(image, (x + (cell_width - image.width) // 2, y + header))
    return np.asarray(sheet)
