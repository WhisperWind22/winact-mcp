"""Exercise read-only cursor evidence via MCP without moving the pointer."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run


@pytest.mark.parametrize("variation, expected", [
    ("outside", "probe_outside_frame"),
    ("overlap_reference", "probe_overlaps_empty_reference"),
    ("reference_changed", "empty_reference_changed"),
    ("source", "probe_overlaps_source"),
    ("lattice", "probe_empty_reference_mismatch"),
    ("texture", "probe_empty_reference_mismatch"),
    ("highlight", "probe_changed_since_observation"),
    ("source_cleared", "held_item_unverified"),
    ("outer_ruling_only", None),
])
def test_two_cell_cursor_probe_distinguishes_evidence_without_input(variation, expected):
    desktop = Desktop()
    desktop.pixels = np.zeros((100, 420, 3), dtype=np.uint8)
    desktop.window["rect"] = rect(-40, 0, 420, 100)
    desktop.pixels[25:50, 35:100] = (20, 120, 220)
    source = rect(10, 10, 140, 70)
    reference = rect(350, 10, 70, 70)
    desktop.cursor = (190, 45)  # Frame-local (230, 45), probe is [160:300].
    if variation == "outside":
        desktop.cursor = (10, 45)
    elif variation == "overlap_reference":
        desktop.cursor = (300, 45)
    elif variation == "source":
        desktop.cursor = (40, 45)
    elif variation == "lattice":
        # A ruling shifted by two pixels is inside a 70px floor-partitioned tile.
        desktop.pixels[10:80, 228] = 40
    elif variation == "texture":
        desktop.pixels[25:50, 210:260] = 4
    elif variation == "outer_ruling_only":
        desktop.pixels[10, 160:300] = 40

    async def scenario(observe, call):
        frame = (await observe())["frame_id"]
        if variation == "reference_changed":
            desktop.pixels[25:50, 366:400] = 4
        elif variation in {"highlight", "source_cleared"}:
            desktop.pixels[17:70, 160:195] = (0, 10, 0)
            if variation == "source_cleared":
                desktop.pixels[10:80, 10:150] = 0
        result, blocks = await call("cursor_state", frame_id=frame, control_lease_token=desktop.token,
                                    source=source, empty_reference=reference)
        data = result["data"]
        assert result["status"] == "ok" and not blocks
        if expected is None:
            assert data["holding_item"] is False and data["confidence"] == 1.0
            assert "uncertainty_reason" not in data
        else:
            assert data["holding_item"] is None and data["confidence"] == 0.0
            assert data["uncertainty_reason"] == expected
            assert data["placement_valid"] is None
        assert data["input_sent"] is False and not desktop.events
        assert data["cursor_position"] == [desktop.cursor[0] + 40, desktop.cursor[1]]

    run(desktop, scenario, "poe2")
