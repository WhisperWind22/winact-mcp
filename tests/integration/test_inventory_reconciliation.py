"""Read-only transfer reconciliation through the public MCP tool on a synthetic desktop."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run

OUTLINE = (230, 51, 150)
LEFT, RIGHT = 30, 205
TOP = 42
CURSOR = (175, 126)
SOURCE = "c1r1"
DEST = "c3r2"
SHARD = "Transmutation Shard"
ORB = "Orb of Transmutation"


def item(name, qty=None):
    if qty is not None:
        return f"Item Class: Currency\nRarity: Currency\n{name}\n--------\nStack Size: {qty}/40"
    return f"Item Class: Weapons\nRarity: Rare\n{name}\n--------\nItem Level: 12"


def grid_item(pixels, left, column, row, w=1, h=1, color=55):
    x, y = left + (column - 1) * 10, TOP + (row - 1) * 10
    view = pixels[y:y + h*10, x:x + w*10]
    view[:] = OUTLINE
    view[1:-1, 1:-1] = color
    view[2:-2:2, 2:-2:3] = (180, 130, 91)
    return view


class Panels(Desktop):
    tool_profile = "poe2"

    def __init__(self):
        super().__init__()
        self.pixels = np.zeros((150, 350, 3), dtype=np.uint8)
        self.window["rect"] = rect(-40, 0, 350, 150)
        self.response = "normal"
        self.texts = {}
        self.clear()

    def clear(self):
        self.pixels.fill(0)
        for left in (LEFT, RIGHT):
            self.pixels[14:22, left:left+11] = (99, 98, 97)
        self.park()
        self.texts.clear()

    def park(self):
        self.cursor = (CURSOR[0] - 40, CURSOR[1])

    def put(self, left, column, row, text, w=1, h=1, color=55, copy=True):
        if copy:
            self.texts[left + (column - 1)*10 + w*5, TOP + (row - 1)*10 + h*5] = text
        return grid_item(self.pixels, left, column, row, w, h, color)

    def hotkey(self, *keys):
        self.copy = self.texts.get((self.cursor[0] + 40, self.cursor[1]))
        super().hotkey(*keys)


def test_summary_page_preserves_no_update_pagination_and_lease_scoped_full_text():
    desktop = Panels()
    copied = item(SHARD, 3)
    desktop.put(LEFT, 1, 1, copied)
    desktop.put(LEFT, 2, 1, copied, copy=False)
    desktop.put(LEFT, 3, 1, copied)
    guard = rect(LEFT, 14, 20, 8)

    async def scenario(observe, call):
        frame = (await observe())["frame_id"]
        capture = dict(frame_id=frame, region=rect(LEFT, TOP, 120, 50), size=12, rows=5,
                       empty_reference=rect(LEFT+110, TOP+40, 10, 10), outline_rgb=OUTLINE, tab_guard=guard)
        result, blocks = await call("inventory_diff", summary=True, **capture)
        assert result["status"] == "ok" and not blocks and not desktop.events
        baseline = result["data"]
        assert baseline["instance_count"] == 3
        legacy, _ = await call("inventory_diff", **capture)
        assert "item_evidence" in legacy["data"] and "counts" not in legacy["data"]
        refused, _ = await call("inventory_diff", summary=True, bind_transfer=True, **capture)
        assert refused["error"] == "invalid_inventory_evidence"

        result, blocks = await call("inspect_many", frame_id=frame, points=baseline["inspect_points"], guard=guard,
                                    options=dict(compact=True, timeout_ms=0, delay_ms=0, limit=2))
        assert result["status"] == "ok" and not blocks and copied not in str(result)
        scan = result["data"]
        assert scan["next_index"] == 2 and scan["retry_indices"] == [1] and scan["resume_id"]
        assert scan["results"][1]["status"] == "no_update" and not scan["results"][1]["usable"]
        assert desktop.events == [("ctrl", "c"), ("ctrl", "c")]

        attachment = dict(snapshot_id=baseline["snapshot_id"], inspection_operation_id=scan["operation_id"],
                          control_lease_token=desktop.token)
        refused, _ = await call("inventory_diff", **attachment)
        assert refused["error"] == "inventory_context_changed"
        attached, blocks = await call("inventory_diff", summary=True, **attachment)
        view = attached["data"]
        assert attached["status"] == "ok" and not blocks and copied not in str(attached)
        assert view["counts"]["copied_footprints"] == 1 and view["instance_count"] == 3
        assert view["inspection"] == {"operation_id": scan["operation_id"], "text_refs": {"c1r1": "text:c1r1"}}
        assert [p["id"] for p in view["inspect_points"]] == ["c2r1", "c3r1"]

        query = dict(operation_id=view["inspection"]["operation_id"], refs=["text:c1r1"])
        refused, _ = await call("operation_results", **query, control_lease_token="foreign")
        assert refused["status"] == "error" and copied not in str(refused)
        full, _ = await call("operation_results", **query, control_lease_token=desktop.token)
        assert full["data"]["results"] == [{"text_ref": "text:c1r1", "text": copied}]
        assert desktop.events == [("ctrl", "c"), ("ctrl", "c")]

    run(desktop, scenario, "poe2")


async def inventory_pair(desktop, observe, call, previous=(None, None), *, both_guards=True):
    frame_id = (await observe())["frame_id"]
    panels = []
    controls = [rect(left, 14, 20, 8) for left in (LEFT, RIGHT)]
    for left, guard, older in zip((LEFT, RIGHT), controls, previous, strict=True):
        result, _ = await call("inventory_diff", frame_id=frame_id, region=rect(left, TOP, 120, 50), size=12, rows=5,
                               empty_reference=rect(left + 110, TOP + 40, 10, 10), outline_rgb=OUTLINE,
                               tab_guard=guard, previous_id=older, control_lease_token=desktop.token, bind_transfer=True)
        assert result["status"] == "ok", result
        panels.append(result["data"])
    points_by_panel = [[r["scan_point"] for r in panel["footprints"]
                        if (r["read_point"]["x"], r["read_point"]["y"]) in desktop.texts] for panel in panels]
    points = points_by_panel[0] + points_by_panel[1]
    if points:
        result, _ = await call("inspect_many", frame_id=frame_id, points=points, guard=controls[0],
                               guards=[controls[1]] if both_guards else [], options=dict(timeout_ms=0, delay_ms=0))
        assert result["status"] == "ok" and result["data"]["confirmed"] == len(points), result
        for panel, selected in zip(panels, points_by_panel, strict=True):
            if selected:
                attached, _ = await call("inventory_diff", snapshot_id=panel["snapshot_id"],
                                         inspection_operation_id=result["data"]["operation_id"],
                                         control_lease_token=desktop.token)
                assert attached["status"] == "ok", attached
    return tuple(p["snapshot_id"] for p in panels)


async def reconcile(desktop, call, before, after, destination_id=None):
    params = dict(source_before=before[0], destination_before=before[1], source_after=after[0],
                  destination_after=after[1], source_id=SOURCE, destination_id=destination_id)
    return await verify_read_only(desktop, call, params)


async def verify_read_only(desktop, call, params):
    original_cursor, original_events = desktop.cursor, desktop.events[:]
    result, _ = await call("inventory_diff", transfer=params, control_lease_token=desktop.token)
    assert result["status"] == "ok", result
    assert desktop.events == original_events and desktop.cursor == original_cursor
    assert result["data"]["input_sent"] is False and result["data"]["replay_authorized"] is False
    return result["data"]


@pytest.mark.parametrize("mode, kind, reason", [
    ("move", "move", "both_panels_and_cursor_verified"),
    ("duplicate", "unknown", "duplicate_item"),
    ("unrelated", "unknown", "unrelated_destination_change"),
    ("unknown_cell", "unknown", "changed_unresolved_cells"),
    ("missing_copy", "unknown", "destination_footprint_or_copy_missing"),
    ("pickup", "pickup_only", "source_on_cursor"),
    ("highlight_only", "not_moved", "source_still_present"),
    ("fragmented", "not_moved", "fragmented"),
    ("different_lease", "unknown", "inventory_snapshot_not_available"),
    ("changed_tab", "unknown", "inventory_changed_since_observation"),
    ("changed_target", "unknown", "target_mismatch"),
    ("wrong_destination", "unknown", "different_destination"),
    ("unordered", "unknown", "inventory_evidence_not_linked"),
    ("unknown_cursor", "unknown", "cursor_unverified"),
    ("guard_incomplete", "unknown", "inventory_inspection_guard_incomplete"),
])
def test_transfer_outcomes_by_both_panels_and_cursor(mode, kind, reason):
    d = Panels()
    text = item("Practice blade")

    def setup(source, dest=False):
        d.clear()
        if source:
            d.put(LEFT, 1, 1, text, 2, 2)
        if mode == "duplicate":
            d.put(LEFT, 5, 1, text, 2, 2)
        if mode == "fragmented":
            for row in range(1, 6):
                for col in range(1, 13):
                    if not (row + col) % 2:
                        d.put(RIGHT, col, row, item("Block"), copy=False)
        if dest:
            d.put(RIGHT, 3, 2, text, 2, 2, copy=mode != "missing_copy")
        if mode == "unrelated" and dest:
            d.put(RIGHT, 9, 1, item("Other item"), color=80)
        if mode == "unknown_cell" and not source:
            d.pixels[TOP + 10, RIGHT + 20:RIGHT + 26] = OUTLINE

    async def scenario(observe, call):
        setup(source=True)
        held = d.pixels[TOP:TOP+20, LEFT:LEFT+20].copy()
        before = await inventory_pair(d, observe, call, both_guards=mode != "guard_incomplete")
        setup(source=mode in {"fragmented", "highlight_only"},
              dest=mode not in {"fragmented", "highlight_only", "pickup", "unknown_cell"})
        if mode == "pickup":
            x, y = CURSOR
            d.pixels[y-10:y+10, x-10:x+10] = held
        after = await inventory_pair(d, observe, call, before)
        d.park()
        if mode == "different_lease":
            d.token = d.lease.acquire(owner="replacement", ttl_ms=30000, force=True)["lease"]["token"]
        elif mode == "changed_tab":
            d.pixels[14, RIGHT] = 255
        elif mode == "changed_target":
            d.window["hwnd"] += 1
        elif mode == "unknown_cursor":
            d.cursor = (RIGHT - 40 + 5, TOP + 5)
        if mode == "unordered":
            before, after = after, before
        result = await reconcile(d, call, before, after, "c2r2" if mode == "wrong_destination" else None)
        assert (result["kind"], result["reason"]) == (kind, reason), result
        assert result["task_result"] == ("verified" if kind == "move" else "mismatch" if kind == "not_moved" else "unknown")
        if mode == "move":
            assert result["source"] == {"id": SOURCE, "read_point": {"x": LEFT + 10, "y": TOP + 10},
                                        "footprint": {"column": 1, "row": 1, "width": 2, "height": 2}}
            assert result["destination"]["id"] == DEST and not result["holding_item"]
            assert not result["instance_identity_verified"]
            assert result["panel_evidence"]["destination_observations"][DEST]["fresh_description_matches_source"]
        elif mode == "duplicate":
            matches = result["panel_evidence"]["other_matching_footprints"]
            assert matches["source_before"]["c5r1"] == "matching_copy"
        elif mode == "missing_copy":
            assert result["panel_evidence"]["destination_observations"][DEST]["fresh_description_matches_source"] is None
        elif mode == "unknown_cell":
            assert result["panel_evidence"]["changed_unresolved_cell_ids"]["destination"]
        elif mode == "pickup":
            assert result["holding_item"] and result["destination_changed_ids"] == []

    run(d, scenario, "poe2")


def test_lease_binding_keeps_legacy_scan_ids_and_requires_a_proven_empty_cell():
    d = Panels()
    d.put(LEFT, 1, 1, item("Practice blade"))

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], region=rect(LEFT, TOP, 120, 50), size=12, rows=5,
                    outline_rgb=OUTLINE, tab_guard=rect(LEFT, 14, 20, 8), control_lease_token=d.token)
        legacy, _ = await call("inventory_diff", **args, empty_reference=rect(LEFT+110, TOP+40, 10, 10))
        assert legacy["data"]["inspect_points"] == [{"id": SOURCE, "x": LEFT+5, "y": TOP+5}]
        rejected, _ = await call("inventory_diff", **args, bind_transfer=True, empty_reference=rect(LEFT, TOP, 10, 10))
        assert rejected["error"] == "inventory_empty_reference_unverified"
        assert d.events == []

    run(d, scenario, "poe2")


@pytest.mark.parametrize("case", ["merge", "conversion", "unsupported_conversion", "imbalanced_conversion"])
def test_transfer_uses_balanced_fresh_stacks_and_only_proven_conversion_types(case):
    d = Panels()
    orb = "An unrelated currency" if case == "unsupported_conversion" else ORB

    async def scenario(observe, call):
        d.put(LEFT, 1, 1, item(SHARD, 5))
        d.put(RIGHT, 3, 2, item(SHARD, 9), color=55)
        if case != "merge":
            d.put(RIGHT, 5, 1, item(orb, 25), color=70)
        before = await inventory_pair(d, observe, call)
        d.clear()
        d.put(RIGHT, 3, 2, item(SHARD, 14 if case == "merge" else 4), color=90)
        if case != "merge":
            d.put(RIGHT, 5, 1, item(orb, 27 if case == "imbalanced_conversion" else 26), color=91)
        after = await inventory_pair(d, observe, call, before)
        d.park()
        result = await reconcile(d, call, before, after, DEST if case == "merge" else None)
        if case == "merge":
            assert result["task_result"] == "verified" and result["kind"] == "merge", result
            assert result["balance"] == {"before": 9, "source": 5, "after": 14}
        elif case == "conversion":
            assert result["task_result"] == "verified" and result["kind"] == "conversion", result
            assert result["balance"] == {"shard_delta": 4 - 9, "orb_delta": 26 - 25, "source_shards": 5,
                                         "before_shard_equivalents": 9 + 25*10, "after_shard_equivalents": 4 + 26*10}
        else:
            assert result["task_result"] == "unknown" and "balance" not in result, result

    run(d, scenario, "poe2")
