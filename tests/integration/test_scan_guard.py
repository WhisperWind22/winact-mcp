"""PoE2 guard safety across the public checked copy boundary."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run


# Quarter-scale stash, including the active tab, grid frame and inventory title.
POINT = {"x": 49, "y": 217}
CONTROL = rect(186, 34, 14, 4)


def test_park_waits_for_fading_letters_but_not_moving_scenery():
    from winact_mcp.core.scan_guard import _card_present

    world = np.full((120, 240, 3), 65, dtype=np.uint8)
    card = np.full_like(world, 8)
    card[10:100:5, 32:200:3] = 180
    fading = card.copy()
    fading[10:100:5, 32:200:3] = 145
    assert _card_present(world, card, fading)
    changed_world = np.full_like(world, 85)
    assert not _card_present(world, card, changed_world)


def test_shortcut_caps_require_stable_ink_not_static_scenery():
    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.core.scan_guard import _shortcut_panel
    from winact_mcp.state.frames import Frame, FrameWindow, Rectangle

    region = CaptureRegion(0, 0, 480, 320)
    window = FrameWindow(1, 2, "PathOfExileSteam.exe", "Game", CaptureRegion(0, 0, 2560, 1440), 1)
    original = np.zeros((320, 480, 3), np.uint8)
    frame = Frame(window, region, original, (0, 0), 0)
    first = original.copy()
    for y in (104, 133, 162):
        first[y:y + 17, 175:207] = (173, 148, 107)
    second = first.copy()
    second[127, 194:209] = 35
    assert _shortcut_panel(frame, first, second, (100, 100)) == Rectangle(
        left=170, top=100, width=224, height=88,
    )
    second[133:150, 175:207] = (110, 95, 65)
    assert _shortcut_panel(frame, first, second, (100, 100)) is None
    assert _shortcut_panel(frame, original, first, (100, 100)) is None


def test_two_shortcut_rows_cover_only_the_changed_strip():
    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.core.scan_guard import _shortcut_panel
    from winact_mcp.state.frames import Frame, FrameWindow, Rectangle

    region = CaptureRegion(0, 0, 480, 320)
    window = FrameWindow(1, 2, "PathOfExileSteam.exe", "Game", CaptureRegion(0, 0, 2560, 1440), 1)
    original = np.full((320, 480, 3), 65, np.uint8)
    frame = Frame(window, region, original, (0, 0), 0)
    first = original.copy()
    first[100:158, 170:436] = 9
    for y in (105, 134):
        first[y:y + 18, 175:207] = (173, 148, 107)
    assert _shortcut_panel(frame, first, first, (100, 100)) == Rectangle(
        left=170, top=100, width=266, height=58,
    )
    first[134:152, 175:207] = 9
    assert _shortcut_panel(frame, first, first, (100, 100)) is None


class Stash(Desktop):
    def __init__(self, change="none"):
        super().__init__()
        self.change = change
        self.response = "normal"
        self.window["rect"] = rect(-40, 0, 640, 360)
        self.pixels = np.full((360, 640, 3), 60, dtype=np.uint8)
        if change != "no_witness":
            for x in (94, 512):
                self.pixels[21:27, x:x + 35] = 205
                self.pixels[21:27, x:x + 35:4] = 15
            self.pixels[33:41, 16:204:3] = 185
            self.pixels[33:41, 16:55] = (106, 128, 5)
            self.pixels[34:39, 18:55:3] = 210
            self.pixels[252, 6:216] = (89, 121, 0)
            self.pixels[43:253, 4] = (89, 121, 0)
        self.pixels[214:220, 46:52] = 135
        self.clean = self.pixels.copy()
        self.moves = []

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        self.moves.append((x + 40, y))
        if self.moves[-1] != (POINT["x"], POINT["y"]):
            if self.change != "persistent":
                self.pixels[:] = self.clean
            if self.change == "hidden_tab":
                self.pixels[33:41, 16:55] = 125
            return
        if self.change == "sequence":
            self.seq += 1
            return
        # New stable panel adjacent to the hovered item; the original upper
        # right control, tab selection and both top grid edges are behind it.
        self.pixels[14:194, :235] = 9
        if self.change != "plain":
            self.pixels[14, :235] = 205
            self.pixels[25:37, 60:185:3] = 203
            self.pixels[90:186:4, 24:208:3] = 173
        if self.change == "outside":
            self.pixels[37:40, 237:242] = 165
        if self.change == "grid":
            self.pixels[252, 6:216] = 60


@pytest.mark.parametrize("single", [True, False])
def test_expected_card_parks_without_click_and_rechecks_before_releasing_text(single):
    desktop = Stash()
    desktop.response = "ownerless"

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], guard=CONTROL, timeout_ms=0)
        if single:
            result, _ = await call("inspect_item", **POINT, **args)
            row = result["data"]
        else:
            result, _ = await call("inspect_many", points=[dict(id="gloves", **POINT)], **args)
            row, = result["data"]["results"]
        assert result["status"] == "ok" and row["usable"], result
        assert row["text"] == ITEM and row["confirmation"] == "repeat_copy_confirmed"
        assert desktop.events == [("ctrl", "c")] * 2
        # Exactly one park, on the uncovered inventory heading, never a slot.
        assert len(desktop.moves) == 3
        x, y = desktop.moves[-1]
        assert 512 <= x < 547 and 21 <= y < 27

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change", ["hidden_tab", "persistent", "no_witness", "plain", "grid", "outside"])
def test_card_cannot_hide_a_changed_control_or_replace_missing_evidence(change):
    desktop = Stash(change)
    guard = rect(186, 34, 58, 8) if change == "outside" else CONTROL

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("inspect_many", frame_id=key, points=[dict(id="a", **POINT)],
                               guard=guard, timeout_ms=0)
        assert result["error"] == "guard_changed", result
        assert result["data"]["results"] == [] and "Quiet Pace" not in str(result)
        assert desktop.events == ([("ctrl", "c")] if change in {"hidden_tab", "persistent"} else [])
        blocked, _ = await call("operation_results", frame_id=key, ref="text:a", control_lease_token=desktop.token)
        assert blocked["error"] == "unknown_reference"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change", ["auto_tab", "extra", "overlap", "stroke", "noise"])
def test_original_controls_required_before_any_hover_but_sparse_noise_is_tolerated(change):
    desktop = Stash()
    extra = rect(312, 120, 42, 18)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        if change == "auto_tab":
            desktop.pixels[33:41, 16:55] = 81
        elif change == "extra":
            desktop.pixels[121:135, 324:340] = 109
        elif change == "stroke":
            desktop.pixels[124, 333:335] = 183
        elif change == "noise":
            desktop.pixels[120:138, 312:354] += 3
            desktop.pixels[124, 318] = 226
            desktop.pixels[130, 340] = 0
        result, _ = await call("inspect_item", frame_id=key, **POINT, guard=CONTROL,
                               guards=[CONTROL if change == "overlap" else extra], timeout_ms=0)
        if change == "noise":
            assert result["data"]["usable"], result
        else:
            assert result["error"] == ("invalid_guards" if change == "overlap" else "guard_changed")
            assert not desktop.moves and not desktop.events

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("mode", ["off", "relaxed"])
def test_guard_mode_applies_to_auto_controls_and_repeat_hover_patch(monkeypatch, single, mode):
    from winact_mcp.core import scan_guard

    desktop = Stash("persistent")
    desktop.response = "ownerless"
    move = desktop.move_to

    def drift(x, y, duration):
        move(x, y, duration)
        desktop.pixels[217, 49] += 10

    desktop.move_to = drift

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        desktop.pixels[33:41, 16:55] = 100
        if mode == "off":
            monkeypatch.setattr(scan_guard, "_anchors", lambda *_: pytest.fail("unexpected calibration"))
            monkeypatch.setattr(desktop, "capture", lambda **_: pytest.fail("unexpected pixel guard"))
        args = dict(frame_id=key, guard=CONTROL, guard_mode=mode, timeout_ms=0)
        if single:
            result, _ = await call("inspect_item", **POINT, **args)
            row = result["data"]
        else:
            result, _ = await call("inspect_many", points=[dict(id="a", **POINT)], **args)
            row, = result["data"]["results"]
        assert row["usable"] and row["confirmation"] == "repeat_copy_confirmed"
        assert desktop.events == [("ctrl", "c")] * 2
        warnings = result["data"].get("warnings", [])
        if mode == "relaxed":
            assert {"active_tab_changed", "item_patch_changed"} <= {w["suspected_reason"] for w in warnings}
        else:
            assert not warnings

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change,error", [
    ("focus", "target_mismatch"), ("cursor", "cursor_moved"), ("dpi", "window_or_display_changed"),
    ("foreign", "clipboard_owner_mismatch"),
])
def test_off_and_fresh_only_still_stop_on_context_loss(change, error):
    desktop = Desktop()
    desktop.response = "ownerless"
    hotkey = desktop.hotkey

    def interrupt(*keys):
        hotkey(*keys)
        if change == "focus":
            desktop.window["hwnd"] += 1
        elif change == "cursor":
            desktop.cursor = (-38, 5)
        elif change == "dpi":
            desktop.dpi += 24
        else:
            desktop.response = "foreign"

    desktop.hotkey = interrupt

    async def scenario(observe, call):
        points = [dict(id=str(i), x=i, y=10) for i in (6, 13)]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], points=points,
                               guard_mode="off", require_tooltip_match=False, allow_ownerless=True)
        assert result["error"] == error and not result["data"]["results"]
        assert "Quiet Pace" not in str(result) and desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("owner", ["normal", "ownerless"])
def test_explicit_fresh_copy_can_ignore_a_contradictory_requested_image(monkeypatch, owner):
    from winact_mcp.core import item_evidence

    desktop = Desktop()
    desktop.response = owner
    move = desktop.move_to

    def show(x, y, duration):
        move(x, y, duration)
        desktop.pixels[5:16, 14:26] = 255

    desktop.move_to = show
    monkeypatch.setattr(item_evidence, "tooltip_verdict", lambda *_: "contradiction")

    async def scenario(observe, call):
        for require in (True, False):
            desktop.pixels[5:16, 14:26] = 0
            result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                   points=[dict(id="a", x=6, y=10)], capture_tooltips=True, delay_ms=0,
                                   guard_mode="off", require_tooltip_match=require)
            row, = result["data"]["results"]
            assert row["image_status"] == "ok" and row["usable"] is not require
            if require:
                assert row["status"] == "tooltip_mismatch" and "text_ref" not in row
            else:
                assert row["text"] == ITEM
                assert row["confirmation"] == ("fresh_copy" if owner == "ownerless" else "pid_matched")
        assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("strict", [False, True])
def test_compact_fresh_only_cannot_weaken_server_owner_policy(strict):
    desktop = Desktop()
    desktop.tool_profile = "poe2"
    desktop.config["poe2_require_clipboard_owner"] = strict
    desktop.response = "ownerless"
    desktop.copy = "Необработанный камень умения\n--------\nУровень: 8"

    async def scenario(observe, call):
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10,
                               guard_mode="off", options=dict(allow_ownerless=True, timeout_ms=0,
                                                              require_tooltip_match=False))
        if strict:
            assert result["error"] == "clipboard_owner_unavailable" and desktop.copy not in str(result)
        else:
            row = result["data"]
            assert row["confirmation"] == "fresh_copy" and row["usable"] and row["format_valid"]
            assert row["text"] == desktop.copy and not row["owner_verified"]
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_clipboard_revision_during_hover_is_not_a_fresh_copy():
    desktop = Stash("sequence")

    async def scenario(observe, call):
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], **POINT,
                               guard=CONTROL, timeout_ms=0)
        assert result["error"] == "clipboard_sequence_changed", result
        assert not desktop.events and "Quiet Pace" not in str(result)

    run(desktop, scenario, "poe2")
