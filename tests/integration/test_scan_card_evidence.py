"""Anonymous synthetic cards: visual evidence and guard refusals through MCP."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run
from tests.integration.test_scan_guard import CONTROL, POINT, CardSeries, Stash
from winact_mcp.core import item_evidence
from winact_mcp.core.scan_guard import _card_present, _same_copy_ink, _same_guarded_card
from winact_mcp.core.tooltip import _runs, probe_tooltip


def _row(card, y, count, color):
    for x in range(35, 35 + 7 * count, 7):
        card[y:y + 9, x:x + 3] = color


class LetteredStash(CardSeries):
    """Four distinct rows; a deterministic recognizer decodes the visible bars."""

    def show(self, index):
        self.pixels[:] = self.clean
        card = self.pixels[14:194, :235]
        card[:] = 9
        card[0] = 205
        _row(card, 14, 6 + index, (205, 170, 80))
        _row(card, 78, 3, (173, 173, 173))
        _row(card, 110, 4, (53, 9, 9))
        if index < 18:
            _row(card, 145, 2 if index in {16, 17} else 5, (9, 9, 43))
        self.copy = (
            f"Item Class: Rings\nRarity: Normal\nRing {index}\n--------\n"
            "Requires: Level 24\n--------\n+22 to maximum Life\n-5% to Cold Resistance\n"
        )


def _recognize_bars(crop, _russian, *, threshold=104):
    lit = crop[..., 0] >= threshold
    text = []
    for start, end in _runs(lit.any(axis=1), 5):
        ink = lit[(start + end) // 2]
        count = sum(1 for _ in _runs(ink, 2))
        if 6 <= count <= 25:
            text.append(f"Ring {count - 6}")
        else:
            line = {2: "-7% to Cold Resistance", 3: "Requires: Level 24",
                    4: "+22 to maximum Life", 5: "-5% to Cold Resistance"}.get(count)
            if line:
                text.append(line)
    return "\n".join(text)


def test_twenty_slots_require_independent_colored_lines_or_a_separate_copy(monkeypatch):
    desktop = LetteredStash()
    desktop.response = "ownerless"
    monkeypatch.setattr(item_evidence, "_read_crop", _recognize_bars)

    async def scenario(observe, call):
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], guard=CONTROL,
                               points=[dict(id=f"slot{i}", x=x, y=y) for i, (x, y) in enumerate(desktop.slots)],
                               capture_tooltips=True, delay_ms=0, timeout_ms=400)
        assert result["status"] == "ok", result
        rows = result["data"]["results"]
        assert [row["confirmation"] for row in rows] == (
            ["tooltip_confirmed"] * 16 + ["tooltip_mismatch"] * 2 + ["repeat_copy_confirmed"] * 2
        )
        assert sum(row["usable"] for row in rows) == 18
        assert sum(row["image_status"] == "ok" for row in rows) == 20
        assert all(not row["owner_verified"] for row in rows)
        for row in rows[16:18]:
            assert row["tooltip_conflict"] == "property_value" and "text_ref" not in row
        assert all("tooltip_conflict" not in row for row in rows if row["usable"])
        assert desktop.events == [("ctrl", "c")] * 22

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change,reason,evidence,card", [
    ("plain", "control_changed", "occlusion_unverified", "lettering_unverified"),
    ("outside", "control_changed", "visible_pixels_changed", "verified"),
    ("tab", "active_tab_changed", "visible_pixels_changed", "verified"),
    ("hidden_tab", "active_tab_changed", "visible_pixels_changed", "cleared"),
])
def test_guard_diagnostics_distinguish_unproven_card_and_exposed_changes(change, reason, evidence, card):
    desktop = Stash(change)
    guard = rect(186, 34, 58, 8) if change == "outside" else CONTROL
    original_move = desktop.move_to

    def move(x, y, duration):
        original_move(x, y, duration)
        if change == "tab" and (x + 40, y) == tuple(POINT.values()):
            # The right end of the tab strip is outside the verified card.
            desktop.pixels[14:194, 180:235] = desktop.clean[14:194, 180:235]
            desktop.pixels[34:38, 204:213] = 25

    desktop.move_to = move

    async def scenario(observe, call):
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                               points=[dict(id="slot", **POINT)], guard=guard, delay_ms=0, timeout_ms=0)
        assert result["error"] == "guard_changed", result
        data = result["data"]
        assert (data["suspected_reason"], data["guard_evidence"], data["tooltip_evidence"]) == (reason, evidence, card)
        assert not data["results"]
        assert desktop.events == ([("ctrl", "c")] if change == "hidden_tab" else [])
        if change == "outside":
            assert data["total_pixels"] < guard["width"] * guard["height"]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change", ["weak_stroke", "item_patch"])
def test_real_item_drift_is_not_a_settling_card(change):
    desktop = LetteredStash()
    desktop.response = "ownerless"
    hotkey = desktop.hotkey

    def changed_copy(*keys):
        hotkey(*keys)
        if change == "weak_stroke":
            # Neither RGB maximum exceeds the generic glyph threshold; the
            # stroke was replaced by a similarly dark colour, not global gain.
            desktop.pixels[159:168, 35:38] = (9, 22, 43)
        else:
            x, y = desktop.slots[0]
            desktop.pixels[y - 1:y + 2, x - 1:x + 2] = 180

    desktop.hotkey = changed_copy

    async def scenario(observe, call):
        x, y = desktop.slots[0]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], guard=CONTROL,
                               points=[dict(id="slot", x=x, y=y)], delay_ms=0, timeout_ms=0)
        assert result["error"] == "guard_changed" and not result["data"]["results"], result
        reason = "tooltip_changed" if change == "weak_stroke" else "item_patch_changed"
        assert result["data"]["suspected_reason"] == reason
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_missing_card_summary_does_not_mark_pid_bound_copy_unusable():
    desktop = Desktop()
    desktop.response = "normal"

    async def scenario(observe, call):
        for capture in (False, True):
            result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                   points=[dict(id="slot", x=10, y=11)], capture_tooltips=capture,
                                   delay_ms=0, timeout_ms=0)
            assert result["status"] == "ok", result
            row, = result["data"]["results"]
            assert row["usable"] and row["confirmation"] == "pid_matched"
            if capture:
                assert row["image_status"] == "unverified"
                assert result["data"]["missing_tooltip_evidence"] == {"unchanged": 1}
            else:
                assert "missing_tooltip_evidence" not in result["data"]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("after", [2, 16, 28], ids=["removed", "delta_below_24", "unchanged"])
def test_ocr_visible_ink_below_30_cannot_be_replaced_after_copy(after, monkeypatch):
    class VeryDimStash(LetteredStash):
        def show(self, index):
            super().show(index)
            self.pixels[154:171, :235] = 2
            _row(self.pixels[14:194, :235], 145, 5, (2, 2, 28))

        def hotkey(self, *keys):
            super().hotkey(*keys)
            _row(self.pixels[14:194, :235], 145, 5, (2, 2, after))

    desktop = VeryDimStash()
    desktop.response = "ownerless"
    monkeypatch.setattr(item_evidence, "_read_crop", lambda crop, ru: _recognize_bars(crop, ru, threshold=64))

    async def scenario(observe, call):
        x, y = desktop.slots[0]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], guard=CONTROL,
                               points=[dict(id="slot", x=x, y=y)], delay_ms=0, timeout_ms=400)
        data = result["data"]
        if after == 28:
            assert result["status"] == "ok" and data["results"][0]["usable"], result
            assert data["results"][0]["confirmation"] == "tooltip_confirmed"
            assert desktop.events == [("ctrl", "c")]
        else:
            assert result["error"] == "guard_changed" and not data["results"], result
            assert data["suspected_reason"] == "tooltip_changed"
            assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize('x', [1, 20], ids=['edge', 'interior'])
@pytest.mark.parametrize('value', [2, 16])
def test_guard_never_accepts_an_ocr_visible_stroke_removed_by_dimmed_redraw(x, value):
    original = np.full((120, 160, 3), 2, np.uint8)
    original[20:30, 45:70] = 100
    original[85:94, x:x + 3] = (2, 2, 28)
    dimmed = np.round(original * .8).astype(np.uint8)
    assert _same_copy_ink(original, dimmed)
    replacement = dimmed.copy()
    replacement[85:94, x:x + 3] = (2, 2, value)
    assert not _same_guarded_card(original, replacement)
    assert not _same_copy_ink(original, replacement)


def test_card_fade_with_only_weak_ink_remaining_is_not_restored():
    clean = np.full((120, 240, 3), 9, np.uint8)
    card = clean.copy()
    _row(card, 54, 5, (53, 9, 9))
    fading = clean.copy()
    _row(fading, 54, 5, (37, 9, 9))
    assert _card_present(clean, card, fading)
    moving_background = np.full_like(clean, 29)
    assert not _card_present(clean, card, moving_background)


def test_card_probe_distinguishes_unchanged_an_unsettled_card_and_ambiguous_panels():
    before = np.zeros((96, 180, 3), np.uint8)
    panel = before.copy()
    panel[12:72, 10:65] = 255
    both = panel.copy()
    both[12:72, 115:170] = 255
    point = (87, 40)
    assert probe_tooltip(before, before, before, point) == (None, "unchanged")
    assert probe_tooltip(before, before, panel, point) == (None, "unstable")
    assert probe_tooltip(before, both, both, point) == (None, "ambiguous")
    assert probe_tooltip(before, panel, panel, point)[1] == "found"