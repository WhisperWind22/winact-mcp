"""Conservative cell-aligned footprint detection on an existing observation."""

from __future__ import annotations

from hashlib import blake2b
import secrets
import time
from typing import Any

from winact_mcp.extensions.grid import Footprint
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle


def geometry(region: Rectangle, size: int, rows: int | None = None) -> dict[str, Any]:
    """Partition exactly as plan_inventory does, including fractional pitches."""
    rows = size if rows is None else rows
    if (size, rows) not in {(12, 12), (24, 24), (12, 5)} or region.width < size * 5 or region.height < rows * 5:
        raise FrameRefusal("invalid_grid_size")
    xs = [region.left + i * region.width // size for i in range(size + 1)]
    ys = [region.top + i * region.height // rows for i in range(rows + 1)]
    shape = {"size": size} if size == rows else {"columns": size, "rows": rows}
    return {
        "grid": {**shape, **region.model_dump()},
        "cell_width": region.width / size, "cell_height": region.height / rows,
        "x_edges": xs, "y_edges": ys,
        "cell_centers": [
            {"id": f"c{x+1}r{y+1}", "x": (xs[x] + xs[x+1]) // 2, "y": (ys[y] + ys[y+1]) // 2}
            for y in range(rows) for x in range(size)
        ],
    }


def _inventory_hint(tile: Any, empty: Any) -> str:
    """Read-only estimate for textured inventory cells, never a free-space proof."""
    import numpy as np

    h, w = min(tile.shape[0], empty.shape[0]), min(tile.shape[1], empty.shape[1])
    if min(h, w) < 16:
        return "unknown"
    # Ignore rulings and the glow at the outer edge. A small texture shift
    # can affect many pixels, but should not hide a high-contrast icon.
    margin = max(2, min(h, w) // 14)
    interior = np.s_[margin:h-margin, margin:w-margin]
    delta = np.subtract(tile[interior], empty[interior], dtype=np.int16)
    peak = np.abs(delta, out=delta).max(axis=2)
    if np.count_nonzero(peak > 22) >= peak.size * 0.25:
        return "occupied"
    if peak.max() <= 20 and np.count_nonzero(peak > 8) <= peak.size * 0.05:
        return "empty"
    return "unknown"


def scan_grid(pixels: Any, region: Rectangle, size: int, empty_reference: Rectangle,
              outline_rgb: tuple[int, int, int] | None, rows: int | None = None) -> dict[str, Any]:
    """Require complete borders, not identical icons or a failed clipboard read."""
    import numpy as np

    from winact_mcp.extensions.slot_vision import slot_match

    rows = size if rows is None else rows
    layout = geometry(region, size, rows)
    if outline_rgb is not None and (len(outline_rgb) != 3 or any(not 0 <= c <= 255 for c in outline_rgb)):
        raise FrameRefusal("invalid_rgb")
    view = region.crop(pixels)
    empty = empty_reference.crop(pixels)
    xs = [x - region.left for x in layout["x_edges"]]
    ys = [y - region.top for y in layout["y_edges"]]
    if empty_reference.width not in {xs[1], xs[-1] - xs[-2]} or empty_reference.height not in {ys[1], ys[-1] - ys[-2]}:
        raise FrameRefusal("invalid_empty_reference")
    mask = None
    if outline_rgb:
        mask = np.ones(view.shape[:2], dtype=bool)
        for channel, value in enumerate(outline_rgb):
            plane = view[:, :, channel]
            mask &= (plane >= max(0, value - 4)) & (plane <= min(255, value + 4))

    # Each segment belongs to the inside edge of its cell. Do not join two
    # adjacent items when both have the same outline color and artwork.
    edges = {}
    marks = {}
    unmarked = []
    for y in range(rows):
        for x in range(size):
            if mask is None:
                unmarked.append((x, y))
                continue
            stroke = mask[ys[y]:ys[y+1], xs[x]:xs[x+1]]
            sides = (stroke[:, 0], stroke[0], stroke[:, -1], stroke[-1])
            edges[x, y] = tuple(bool(side.all()) for side in sides)
            # A partial outline is neither a confirmed item nor empty space.
            present = tuple(bool(side.any()) for side in sides)
            if any(present):
                marks[x, y] = present
            else:
                unmarked.append((x, y))

    found = []
    occupied: set[tuple[int, int]] = set()
    for (x, y), (left, top, _, _) in edges.items():
        if not left or not top:
            continue
        right, bottom = x, y
        while (right, y) in edges and not edges[right, y][2]:
            right += 1
        while (x, bottom) in edges and not edges[x, bottom][3]:
            bottom += 1
        if (right, bottom) not in edges:
            continue
        if any(edges.get((i, j)) != (i == x, j == y, i == right, j == bottom)
               for i in range(x, right+1) for j in range(y, bottom+1)):
            continue
        found.append(Footprint(id=f"c{x+1}r{y+1}", column=x+1, row=y+1,
                               width=right-x+1, height=bottom-y+1))
        occupied.update((i, j) for i in range(x, right+1) for j in range(y, bottom+1))

    # A break in an outline can hide an empty-looking interior. Keep cells
    # bracketed by residual marks on three sides unknown, not empty. Complete
    # neighbouring footprints must not provide the marks for this inference.
    left_edges, right_edges = [size] * rows, [-1] * rows
    top_edges, bottom_edges = [rows] * size, [-1] * size
    for (x, y), (left, top, right, bottom) in marks.items():
        if (x, y) in occupied:
            continue
        if left:
            left_edges[y] = min(x, left_edges[y])
        if right:
            right_edges[y] = max(x, right_edges[y])
        if top:
            top_edges[x] = min(y, top_edges[x])
        if bottom:
            bottom_edges[x] = max(y, bottom_edges[x])
    free = {(x, y) for x, y in unmarked
            if (x, y) not in occupied
            and sum((left_edges[y] < x, x < right_edges[y], top_edges[x] < y, y < bottom_edges[x])) < 3
            and slot_match(view[ys[y]:ys[y+1], xs[x]:xs[x+1]], empty)}
    occupancy = [["occupied" if (x, y) in occupied else "empty" if (x, y) in free else "unknown"
                  for x in range(size)] for y in range(rows)]

    if rows == 5 and outline_rgb is None:
        # Only the read-only backpack map may use estimates. Stash sorting
        # and empty_cells retain their original strict evidence contract.
        for x, y in unmarked:
            if (x, y) not in free:
                occupancy[y][x] = _inventory_hint(view[ys[y]:ys[y+1], xs[x]:xs[x+1]], empty)

    def cells(state: str) -> list[dict[str, int]]:
        return [{"column": x+1, "row": y+1} for y, line in enumerate(occupancy)
                for x, value in enumerate(line) if value == state]

    return {"grid": layout["grid"], "footprints": [item.model_dump() for item in found],
            "empty_cells": [{"column": x+1, "row": y+1} for x, y in unmarked if (x, y) in free],
            "unknown_cells": cells("unknown"), "occupancy": occupancy,
            "occupancy_estimated": rows == 5 and outline_rgb is None,
            "points": [{"id": f.id, "x": region.left + (xs[f.column-1] + xs[f.column-1+f.width]) // 2,
                        "y": region.top + (ys[f.row-1] + ys[f.row-1+f.height]) // 2} for f in found]}


class GridChanges:
    """Short-lived cell signatures, never pixels or authority to reuse item text."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, tuple[Any, ...], list[bytes]]] = {}

    def compare(self, frame: Frame, region: Rectangle, size: int, rows: int | None,
                data: dict[str, Any], since_id: str | None) -> None:
        import numpy as np

        now = time.monotonic()
        self._entries = {k: v for k, v in self._entries.items() if v[0] > now}
        layout = data if "cell_centers" in data else geometry(region, size, rows)
        identity = (frame.window, frame.region, frame.foreground_generation, layout["grid"])
        previous = self._entries.get(since_id) if since_id is not None else None
        if since_id is not None and (previous is None or previous[1] != identity):
            raise FrameRefusal("grid_snapshot_mismatch")
        xs, ys = layout["x_edges"], layout["y_edges"]
        digests = []
        changed = []
        points = {}
        empty = {(cell["column"], cell["row"]) for cell in data.get("empty_cells", ())}
        footprints = {
            (x, y): point
            for item, point in zip(data.get("footprints", ()), data.get("points", ()), strict=True)
            for y in range(item["row"], item["row"] + item["height"])
            for x in range(item["column"], item["column"] + item["width"])
        }
        for index, point in enumerate(layout["cell_centers"]):
            y, x = divmod(index, size)
            tile = frame.pixels[ys[y]:ys[y+1], xs[x]:xs[x+1]]
            digest = blake2b(np.ascontiguousarray(tile).data, digest_size=16).digest()
            digests.append(digest)
            if previous and previous[2][index] == digest:
                continue
            changed.append({"column": x+1, "row": y+1})
            if (x+1, y+1) not in empty:
                # A changed tile of a known multi-cell item schedules its
                # footprint once. An estimated empty tile is still unproved.
                inspect = footprints.get((x+1, y+1), point)
                points[inspect["id"]] = inspect
        frame.check_age()
        if len(self._entries) >= 4:
            del self._entries[next(iter(self._entries))]
        key = secrets.token_hex(16)
        self._entries[key] = (now + 120, identity, digests)
        data.update(snapshot_id=key, changed_cells=changed, changed_points=list(points.values()))
