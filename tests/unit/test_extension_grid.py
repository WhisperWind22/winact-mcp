import pytest

from winact_mcp.extensions.grid import Cell, Footprint, Grid, Request, plan_inventory
from winact_mcp.extensions.grid_vision import scan_grid
from winact_mcp.state.frames import Rectangle


@pytest.mark.parametrize("size", [12, 24])
def test_scan_distinguishes_adjacent_rings_and_single_large_item(size):
    import numpy as np

    pixels = np.zeros((size * 8, size * 8, 3), dtype=np.uint8)
    for x, width in ((0, 8), (8, 8), (16, 16)):
        pixels[:width, x:x+width] = (180, 210, 150)
        pixels[1:width-1, x+1:x+width-1] = 22
    pixels[20, 2] = 50
    box = Rectangle(left=0, top=0, width=size*8, height=size*8)
    empty = Rectangle(left=0, top=32, width=8, height=8)
    result = scan_grid(pixels, box, size, empty, (180, 210, 150))
    assert [(p["x"], p["y"]) for p in result["points"]] == [(4, 4), (12, 4), (24, 8)]
    assert result["unknown_cells"] == [{"column": 1, "row": 3}]
    assert len(result["empty_cells"]) == size * size - 7


GRID = Grid(size=12, left=7, top=11, width=125, height=127)


def test_fractional_pitch_scans_each_footprint_once_in_row_major_order():
    result = plan_inventory(GRID, [
        Footprint(id="last", column=11, row=11, width=2, height=2),
        Footprint(id="first", column=12, row=1, width=1, height=1),
    ])
    scans = result.data["scan_targets"]
    assert [scan["id"] for scan in scans] == ["first", "last"]
    assert scans[1]["center"] == {"x": 121, "y": 127}
    assert result.data["counts"]["occupied_cells"] == 5
    assert {"column": 12, "row": 12} not in result.data["unknown_cells"]


@pytest.mark.parametrize("size", [12, 24])
def test_reserves_only_common_columns_in_order_and_never_rotates(size):
    grid = Grid(size=size, left=0, top=0, width=240, height=240)
    empty = [Cell(column=x, row=y) for x, y in [
        (1, 1), (2, 1), (2, 2), (3, 2), (5, 2), (5, 3),
        (size - 1, 1), (size, 1), (size - 1, 2), (size, 2), (size, 3),
    ]]
    result = plan_inventory(grid, empty_cells=empty, requests=[
        Request(id="square", width=2, height=2),
        Request(id="second", width=2, height=2),
        Request(id="vertical", width=1, height=2),
        Request(id="horizontal", width=2, height=1),
    ])
    data = result.data
    assert [(p["id"], p["column"], p["row"]) for p in data["placements"]] == [
        ("square", size - 1, 1), ("vertical", 2, 1),
    ]
    assert [p["id"] for p in data["unplaced"]] == ["second", "horizontal"]
    # A vertical pair at column 5 remains free, but the horizontal request cannot rotate.
    assert data["counts"]["unreserved_empty_cells"] == 5
    assert {"column": 1, "row": 2} in data["unknown_cells"]


@pytest.mark.parametrize(("evidence", "error"), [
    ({"empty_cells": [Cell(column=2, row=2)]}, "occupied_empty_conflict"),
    ({"requests": [Request(id="private-item", width=1, height=1)]}, "duplicate_id"),
    ({"empty_cells": [Cell(column=13, row=2)]}, "cell_outside_grid"),
])
def test_conflicting_evidence_returns_no_partial_plan_or_id(evidence, error):
    item = Footprint(id="private-item", column=1, row=1, width=2, height=2)
    result = plan_inventory(GRID, [item], **evidence)
    assert result.error == error
    assert not result.data and "private-item" not in result.text
