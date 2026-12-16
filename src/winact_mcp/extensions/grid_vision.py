"""Conservative cell-aligned footprint detection on an existing observation."""

from __future__ import annotations

from typing import Any

from winact_mcp.extensions.grid import Cell, Footprint, Grid, plan_inventory
from winact_mcp.state.frames import FrameRefusal, Rectangle


def geometry(region: Rectangle, size: int) -> dict[str, Any]:
    """Partition exactly as plan_inventory does, including fractional pitches."""
    xs = [region.left + i * region.width // size for i in range(size + 1)]
    ys = [region.top + i * region.height // size for i in range(size + 1)]
    return {
        "grid": {"size": size, **region.model_dump()},
        "cell_width": region.width / size, "cell_height": region.height / size,
        "x_edges": xs, "y_edges": ys,
        "cell_centers": [
            {"id": f"c{x+1}r{y+1}", "x": (xs[x] + xs[x+1]) // 2, "y": (ys[y] + ys[y+1]) // 2}
            for y in range(size) for x in range(size)
        ],
    }


def scan_grid(pixels: Any, region: Rectangle, size: int, empty_reference: Rectangle,
              outline_rgb: tuple[int, int, int]) -> dict[str, Any]:
    """Require complete borders, not identical icons or a failed clipboard read."""
    import numpy as np

    from winact_mcp.extensions.slot_vision import slot_match

    if size not in (12, 24) or min(region.width, region.height) < size * 5:
        raise FrameRefusal("invalid_grid_size")
    if len(outline_rgb) != 3 or any(not 0 <= c <= 255 for c in outline_rgb):
        raise FrameRefusal("invalid_rgb")
    view = region.crop(pixels)
    grid = Grid.model_validate({"size": size, **region.model_dump()})
    empty = empty_reference.crop(pixels)
    xs = [x * region.width // size for x in range(size + 1)]
    ys = [y * region.height // size for y in range(size + 1)]
    if empty_reference.width not in {xs[1], xs[-1] - xs[-2]} or empty_reference.height not in {ys[1], ys[-1] - ys[-2]}:
        raise FrameRefusal("invalid_empty_reference")
    mask = np.ones(view.shape[:2], dtype=bool)
    for channel, value in enumerate(outline_rgb):
        plane = view[:, :, channel]
        mask &= (plane >= max(0, value - 4)) & (plane <= min(255, value + 4))

    # Each segment belongs to the inside edge of its cell. Do not join two
    # adjacent items when both have the same outline color and artwork.
    edges = {}
    unmarked = []
    for y in range(size):
        for x in range(size):
            stroke = mask[ys[y]:ys[y+1], xs[x]:xs[x+1]]
            sides = (stroke[:, 0], stroke[0], stroke[:, -1], stroke[-1])
            edges[x, y] = tuple(bool(side.all()) for side in sides)
            # A partial outline is neither a confirmed item nor empty space.
            if not any(side.any() for side in sides):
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

    # The centre of a large outline can be indistinguishable from the empty
    # reference. Give the complete footprint priority over its individual cells.
    free = [Cell(column=x+1, row=y+1) for x, y in unmarked
            if (x, y) not in occupied and slot_match(view[ys[y]:ys[y+1], xs[x]:xs[x+1]], empty)]
    result = plan_inventory(grid, footprints=found, empty_cells=free)
    if result.error:
        raise FrameRefusal(result.error)
    return {"grid": grid.model_dump(), "footprints": [item.model_dump() for item in found],
            "empty_cells": [cell.model_dump() for cell in free], "unknown_cells": result.data["unknown_cells"],
            "points": [{"id": row["id"], **row["center"]} for row in result.data["scan_targets"]]}
