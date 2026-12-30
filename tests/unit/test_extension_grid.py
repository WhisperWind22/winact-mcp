from dataclasses import replace
import time

import pytest

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.extensions.grid import Cell, Footprint, Grid, Request, SortItem, plan_inventory
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.grid_vision import GridChanges, scan_grid
from winact_mcp.state.frames import Frame, FrameRefusal, FrameWindow, Rectangle


def test_equally_supported_grids_do_not_select_a_tab_by_accident():
    import numpy as np

    pixels = np.zeros((300, 660, 3), dtype=np.uint8)
    for x in (20, 380):
        for step in range(0, 241, 20):
            pixels[30:271, x+step] = 134
            pixels[30+step, x:x+241] = 134
    with pytest.raises(FrameRefusal, match="grid_ambiguous"):
        calibrate(pixels)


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

    screen = CaptureRegion(-80, 0, box.width, box.height)
    frame = Frame(FrameWindow(1, 2, "PathOfExile.exe", "PoE", screen, 1), screen, pixels,
                  (-79, 1), time.monotonic() + 10, foreground_generation=1)
    changes = GridChanges()
    changes.compare(frame, box, size, None, result, None)
    assert [(p["x"], p["y"]) for p in result["changed_points"]] == [(4, 4), (12, 4), (24, 8), (4, 20)]

    updated_pixels = pixels.copy()
    updated_pixels[10, 26] = 70  # bottom-right tile of the same 2×2 item
    updated = scan_grid(updated_pixels, box, size, empty, (180, 210, 150))
    same_layout = replace(frame, pixels=updated_pixels)
    changes.compare(same_layout, box, size, None, updated, result["snapshot_id"])
    assert updated["changed_cells"] == [{"column": 4, "row": 2}]
    assert updated["changed_points"] == [{"id": "c3r1", "x": 24, "y": 8}]
    with pytest.raises(FrameRefusal, match="grid_snapshot_mismatch"):
        changes.compare(replace(same_layout, foreground_generation=2), box, size, None, updated, result["snapshot_id"])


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


def _item(name, x, y=1, width=1, height=1):
    return Footprint(id=name, column=x, row=y, width=width, height=height)


def _metadata(items):
    return [SortItem(id=p.id, item_class=p.id, required_level=None) for p in items]


def _replay(result, items, empty):
    """Replay complete rectangles without allowing swaps, pickup overlap or unknowns."""
    assert not result.error
    plan = result.data["sort"]
    free = {(c.column, c.row) for c in empty}
    actual = {p.id: p.model_dump() for p in items}

    def cells(target):
        return {(target["column"] + dx, target["row"] + dy)
                for dx in range(target["width"]) for dy in range(target["height"])}

    for move in plan["moves"]:
        source, dest = move["source"], move["destination"]
        assert actual[move["id"]].items() <= source.items()
        assert (dest["id"], dest["width"], dest["height"]) == (
            move["id"], source["width"], source["height"],
        )
        assert cells(dest) <= free
        free.difference_update(cells(dest))
        free.update(cells(source))
        actual[move["id"]] = dest
    assert len(plan["targets"]) == len(actual)
    assert [row["id"] for row in plan["targets"]] == [
        p["id"] for p in sorted(actual.values(), key=lambda p: (p["row"], p["column"]))
    ]
    for target in plan["targets"]:
        assert actual[target["id"]].items() <= target.items()
    return plan


def test_sort_by_class_then_required_level_null_first_and_scans_stay_in_original_order():
    items = [_item("boots", 4), _item("ring", 1), _item("unknown", 2), _item("belt", 3)]
    evidence = [
        SortItem(id="unknown", item_class="Armour", required_level=None),
        SortItem(id="belt", item_class="armour", required_level=21),
        SortItem(id="boots", item_class="ARMOUR", required_level=3),
        SortItem(id="ring", item_class="Rings", required_level=1),
    ]
    empty = [Cell(column=5, row=1)]
    result = plan_inventory(GRID, items, empty, sort_items=evidence)
    plan = _replay(result, items, empty)
    assert [p["id"] for p in result.data["scan_targets"]] == ["ring", "unknown", "belt", "boots"]
    assert [p["id"] for p in plan["targets"]] == ["unknown", "boots", "belt", "ring"]


@pytest.mark.parametrize("size", [12, 24])
def test_sort_preview_preserves_duplicate_fingerprints_and_shares_one_buffer(size):
    grid = Grid(size=size, left=0, top=0, width=240, height=240)
    # Two ordered trailing classes make shifting the tail into the only
    # vacancy costlier than breaking the cycle between the two pairs.
    items = [_item(name, x, width=2, height=2)
             for x, name in zip((1, 3, 5, 7, 9, 11), ("b1", "b2", "a1", "a2", "c", "d"))]
    evidence = [
        SortItem(id="b1", item_class="Boots", required_level=0, fingerprint="pair-b"),
        SortItem(id="b2", item_class="Boots", required_level=0, fingerprint="pair-b"),
        SortItem(id="a1", item_class="boots", fingerprint="pair-a"),
        SortItem(id="a2", item_class="boots", required_level=None, fingerprint="pair-a"),
        SortItem(id="c", item_class="Rings"),
        SortItem(id="d", item_class="Wands"),
    ]
    empty = [Cell(column=x, row=y) for x in (size - 1, size) for y in (size - 1, size)]
    result = plan_inventory(grid, items, empty, sort_items=evidence, dry_run=True)
    plan = _replay(result, items, empty)
    assert result.data["dry_run"] is True
    assert [p.get("fingerprint") for p in plan["targets"]] == [
        "pair-a", "pair-a", "pair-b", "pair-b", None, None,
    ]
    assert plan["conservation"] == {
        "instance_count": 6, "fingerprint_counts": {"pair-a": 2, "pair-b": 2}, "unfingerprinted_items": 2,
    }
    assert plan["moved_items"] == 4
    assert plan["move_count"] == 5
    assert sum(move["temporary"] for move in plan["moves"]) == 1


def test_sort_refuses_execution_and_destinations_on_another_tab():
    items = [_item("a", 1)]
    result = plan_inventory(GRID, items, sort_items=_metadata(items), dry_run=False)
    assert result.error == "dry_run_required"
    assert not result.data
    result = plan_inventory(GRID, items, sort_items=[{"id": "a", "item_class": "Boots", "tab": "other"}])
    assert result.error == "invalid_inventory_input"
    assert not result.data


@pytest.mark.parametrize("size", [12, 24])
def test_sort_can_leave_gaps_to_move_only_one_large_item(size):
    grid = Grid(size=size, left=0, top=0, width=240, height=240)
    items = [_item("z", 1, width=2, height=3), _item("a", 3), _item("b", 4)]
    empty = [Cell(column=x, row=y) for x in (size - 1, size) for y in (1, 2, 3)]
    result = plan_inventory(grid, items, empty, sort_items=_metadata(items))
    plan = _replay(result, items, empty)
    assert plan["move_count"] == plan["moved_items"] == 1
    assert plan["moves"][0]["id"] == "z"
    assert plan["moves"][0]["destination"]["column"] == size - 1
    assert not plan["moves"][0]["temporary"]


def test_sort_cycle_uses_confirmed_scratch_space_and_leaves_matching_tie_untouched():
    items = [_item("b", 1), _item("a1", 2), _item("a2", 3), _item("c", 4), _item("d", 5)]
    evidence = [SortItem(id=p.id, item_class=p.id[0], required_level=0) for p in items]
    empty = [Cell(column=12, row=12)]
    plan = _replay(plan_inventory(GRID, items, empty, sort_items=evidence), items, empty)
    assert [p["id"] for p in plan["targets"]] == ["a2", "a1", "b", "c", "d"]
    assert plan["move_count"] == 3 and plan["moved_items"] == 2
    assert [m["temporary"] for m in plan["moves"]] == [True, False, False]
    assert plan["moves"][0]["destination"]["row"] == 12


def test_sort_stages_partially_overlapping_large_item_before_small_blocker():
    items = [_item("b", 1, width=2), _item("a", 3), _item("c", 4), _item("d", 5), _item("e", 6)]
    empty = [Cell(column=x, row=12) for x in (1, 2)]
    plan = _replay(plan_inventory(GRID, items, empty, sort_items=_metadata(items)), items, empty)
    assert [m["id"] for m in plan["moves"]] == ["b", "a", "b"]
    assert plan["moves"][0]["temporary"]
    assert plan["moves"][-1]["destination"]["column"] == 2


def test_sort_keeps_already_sorted_mixed_shapes_and_gaps_without_free_cells():
    items = [_item("b", 1, 9, 2, 3), _item("a", 3, 2)]
    result = plan_inventory(GRID, items, sort_items=_metadata(items))
    plan = _replay(result, items, [])
    assert plan["moves"] == [] and plan["targets"] == result.data["scan_targets"]


@pytest.mark.parametrize(("items", "empty", "reason"), [
    ([_item("b", 1), _item("a", 2)], [], "no_confirmed_buffer"),
    ([_item("b", 1), _item("a", 2, height=2)], [], "no_confirmed_sort_layout"),
    # E can move to 9, but the remaining cycle needs a two-cell buffer.
    ([_item("b", 1, width=2), _item("a", 3, width=2), _item("c", 5, width=2),
      _item("e", 7), _item("d", 8)], [Cell(column=9, row=1)], "no_confirmed_buffer"),
    ([_item("b", 1, width=2), _item("a", 3, width=2), _item("c", 5, width=2)],
     [Cell(column=12, row=11), Cell(column=12, row=12)], "no_confirmed_buffer"),
])
def test_sort_cannot_rotate_use_unknown_space_or_return_partial_steps(items, empty, reason):
    result = plan_inventory(GRID, items, empty, sort_items=_metadata(items))
    assert result.error == reason
    assert not result.data


@pytest.mark.parametrize(("evidence", "requests", "reason"), [
    ([], None, "sort_metadata_mismatch"),
    ([_item("other", 1)], None, "sort_metadata_mismatch"),
    ([_item("private", 1)] * 2, None, "duplicate_id"),
    ([_item("private", 1)], [Request(id="new", width=1, height=1)], "sort_with_requests"),
])
def test_sort_requires_one_to_one_evidence_and_no_new_requests(evidence, requests, reason):
    result = plan_inventory(GRID, [_item("private", 1)], requests=requests, sort_items=_metadata(evidence))
    assert result.error == reason
    assert not result.data and "private" not in result.text


@pytest.mark.parametrize("entry", [
    {"item_class": " ", "required_level": None},
    {"item_class": "Ring", "required_level": -1},
    {"item_class": "Ring", "required_level": True},
    {"item_class": "Ring", "item_level": 42},
])
def test_sort_rejects_invalid_class_required_level_or_item_level_substitution(entry):
    result = plan_inventory(GRID, [_item("x", 1)], sort_items=[{"id": "x", **entry}])
    assert result.error == "invalid_inventory_input"
    assert not result.data
