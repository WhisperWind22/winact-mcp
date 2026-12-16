"""Pixel-only hover evidence and labelled sheets; no capture or input dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from winact_mcp.state.frames import Rectangle

_MIN_WIDTH, _MIN_HEIGHT = 8, 6
_MAX_WIDTH, _MAX_HEIGHT = 1024, 1536
_MAX_GAP = 96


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


def find_tooltip(baseline: Any, first: Any, second: Any, point: tuple[int, int]) -> Rectangle | None:
    """Find one new, stable, filled panel beside the pointer in observe pixels.

    Inputs are aligned HxWx3 uint8 frames. Only 8x6 through 1024x1536 panels
    within 96 px and covering at most 40% of the observation qualify. Require
    two new edges and visible boundaries in both samples wherever not clipped.
    This is not OCR: sparse, translucent, touching or animating panels can be
    missed, and a visually identical new popup cannot be distinguished by role.
    """
    import numpy as np

    if (baseline.ndim != 3 or baseline.shape[2] != 3
            or any(a.shape != baseline.shape or a.dtype != np.uint8 for a in (baseline, first, second))):
        return None
    height, width = baseline.shape[:2]
    x, y = point
    if not (0 <= x < width and 0 <= y < height):
        return None

    # One extra pixel on each side prevents a larger change from being cut to fit.
    dx, dy = _MAX_WIDTH + _MAX_GAP + 1, _MAX_HEIGHT + _MAX_GAP + 1
    x0, y0 = max(0, x - dx), max(0, y - dy)
    area = np.s_[y0:y + dy + 1, x0:x + dx + 1]
    new = _changed(baseline[area], second[area], 16)
    if not new.any():
        return None
    unstable = _changed(first[area], second[area], 6)
    new &= ~unstable
    result = None
    for x1, t, r, b in _panels(new):
        w, h = r - x1, b - t
        if w > _MAX_WIDTH or h > _MAX_HEIGHT or w * h > 0.4 * width * height:
            continue
        left, top, right, bottom = x1 + x0, t + y0, r + x0, b + y0
        if not 0 < max(left - x, x - right + 1) <= _MAX_GAP or max(top - y, y - bottom + 1) > _MAX_GAP:
            continue
        if new[t:b, x1:r].mean() < 0.7 or unstable[t:b, x1:r].mean() > 0.01:
            continue
        bounds = left, top, right, bottom
        if not all(_edges(first, *bounds)) or not all(_edges(second, *bounds)):
            continue
        if sum(not edge for edge in _edges(baseline, *bounds)) < 2:
            continue
        if result is not None:
            return None
        result = Rectangle(left=left, top=top, width=w, height=h)
    return result


def contact_sheet(entries: list[tuple[str, Any | None]], columns: int) -> Any:
    """Tile 1–20 labelled RGB crops in order, never substituting a source frame.

    Accept 1–5 columns and 1–32 printable ASCII characters per ID. None keeps
    its labelled slot. Crops shrink proportionally, never enlarge; the RGB
    uint8 output is at most 2000x4096 pixels including headers and padding.
    """
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    if not 1 <= len(entries) <= 20 or not 1 <= columns <= 5:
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
