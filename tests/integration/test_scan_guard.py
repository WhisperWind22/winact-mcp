"""PoE2 guard safety across the public checked copy boundary."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run
from winact_mcp.core.action_engine import ActionDeliveryError


# Quarter-scale stash, including the active tab, grid frame and inventory title.
POINT = {"x": 49, "y": 217}
CONTROL = rect(186, 34, 14, 4)


@pytest.mark.parametrize('case', ['skills_inventory', 'bad_title', 'one_row', 'cropped', 'stash'])
def test_skills_inventory_replaces_legacy_rim_only_with_positive_chrome(case, monkeypatch):
    from hashlib import sha256

    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.core.scan_guard import _anchors
    from winact_mcp.core.scan_vision import guard_diagnostics
    from winact_mcp.extensions import gem_socket, grid_calibration
    from winact_mcp.state.frames import Frame, FrameRefusal, FrameWindow, Rectangle

    pixels = np.zeros((1130, 2554, 3), np.uint8)
    rim = Rectangle(left=120, top=933, width=640, height=10)
    pixels[933:943, 120:760:2] = 100
    fixed = []
    for x, y, w, h, _ in gem_socket._SKILLS_INVENTORY_CHROME:
        patch = pixels[y-75:y-75+h, x:x+w]
        patch[:, ::2] = 160
        fixed.append((x, y, w, h, sha256(patch.tobytes()).hexdigest()))
    monkeypatch.setattr(gem_socket, '_SKILLS_INVENTORY_CHROME', tuple(fixed))
    for y in (295, 493):
        pixels[y+12:y+60, 76:100] = (111, 22, 3)
        pixels[y+60:y+92, 748:796] = (4, 33, 112)
    monkeypatch.setattr(gem_socket, '_BUTTONS', {sha256(pixels[307:355, 76:100].tobytes()).hexdigest()})
    monkeypatch.setattr(gem_socket, '_RIGHT_EDGES', {sha256(pixels[355:387, 748:796].tobytes()).hexdigest()})

    def calibrate(_pixels):
        if case == 'stash':
            return Rectangle(left=22, top=93, width=840, height=840), 12
        raise FrameRefusal("fixture_no_stash")

    monkeypatch.setattr(grid_calibration, 'calibrate', calibrate)
    if case == 'bad_title':
        pixels[9, 374] ^= 1
    elif case == 'one_row':
        pixels[505, 76] ^= 1
    if case == 'cropped':
        pixels = pixels[:, :950]
    region = CaptureRegion(0, 75, pixels.shape[1], 1130)
    window = FrameWindow(10, 51, "PathOfExileSteam.exe", "Game", CaptureRegion(0, 0, 2560, 1440), 1)
    frame = Frame(window, region, pixels, (1870, 892), 0)
    anchors, _, tabs, _ = _anchors(frame)
    header = Rectangle(left=68, top=493, width=751, height=61)
    if case == 'skills_inventory':
        assert header in anchors and rim not in anchors and not tabs
        changed = pixels.copy()
        changed[rim.top:rim.top+rim.height, rim.left:rim.left+rim.width] ^= 31
        assert not guard_diagnostics(tuple(anchors), pixels, changed)
        changed[510:515, 213:240] ^= 31
        refused = guard_diagnostics(tuple(anchors), pixels, changed)
        assert anchors[refused['guard_index']] == header and refused['suspected_reason'] == 'control_changed'
    elif case == 'stash':
        assert header not in anchors and tabs
    else:
        assert header not in anchors and rim in anchors and tabs


def test_park_waits_for_fading_letters_but_not_moving_scenery():
    from winact_mcp.core.scan_vision import card_present

    world = np.full((120, 240, 3), 65, dtype=np.uint8)
    card = np.full_like(world, 8)
    card[10:100:5, 32:200:3] = 180
    fading = card.copy()
    fading[10:100:5, 32:200:3] = 145
    assert card_present(world, card, fading)
    changed_world = np.full_like(world, 85)
    assert not card_present(world, card, changed_world)


def test_shortcut_caps_require_stable_ink_not_static_scenery():
    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.core.scan_vision import shortcut_panel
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
    assert shortcut_panel(frame, first, second, (100, 100)) == Rectangle(
        left=170, top=100, width=224, height=88,
    )
    second[133:150, 175:207] = (110, 95, 65)
    assert shortcut_panel(frame, first, second, (100, 100)) is None
    assert shortcut_panel(frame, original, first, (100, 100)) is None


def test_two_shortcut_rows_cover_only_the_changed_strip():
    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.core.scan_vision import shortcut_panel
    from winact_mcp.state.frames import Frame, FrameWindow, Rectangle

    region = CaptureRegion(0, 0, 480, 320)
    window = FrameWindow(1, 2, "PathOfExileSteam.exe", "Game", CaptureRegion(0, 0, 2560, 1440), 1)
    original = np.full((320, 480, 3), 65, np.uint8)
    frame = Frame(window, region, original, (0, 0), 0)
    first = original.copy()
    first[100:158, 170:436] = 9
    for y in (105, 134):
        first[y:y + 18, 175:207] = (173, 148, 107)
    assert shortcut_panel(frame, first, first, (100, 100)) == Rectangle(
        left=170, top=100, width=266, height=58,
    )
    first[134:152, 175:207] = 9
    assert shortcut_panel(frame, first, first, (100, 100)) is None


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


@pytest.mark.parametrize("tool,args", [
    ("inspect_item", {"x": 6, "y": 10, "require_tooltip_match": False}),
    ("inspect_many", {"points": [{"id": "a", "x": 6, "y": 10}], "require_tooltip_match": False}),
    ("hover_scan", {"points": [{"id": "a", "x": 6, "y": 10}], "delay_ms": 0}),
])
def test_scan_off_skips_id_only_pixel_guard(tool, args):
    desktop = Desktop()
    desktop.response = "normal"

    async def scenario(observe, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only")
        desktop.pixels[0, 0] = 99
        result, _ = await call(tool, frame_id=frame["data"]["frame_id"],
                               guard_mode="off", timeout_ms=0, **args)
        assert result["status"] == "ok", result
        assert desktop.cursor == (-34, 10)
        assert desktop.events == ([] if tool == "hover_scan" else [("ctrl", "c")])

    run(desktop, scenario, "poe2")


def test_explicit_frame_landmarks_block_copy_even_when_local_guards_are_off():
    desktop = Desktop()
    desktop.response = "normal"

    async def scenario(_, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=[rect(0, 0, 4, 4)])
        desktop.pixels[1, 1] = 202
        result, _ = await call("inspect_many", frame_id=frame["data"]["frame_id"], guard_mode="off",
                               points=[{"id": "a", "x": 6, "y": 10}])
        assert result["error"] == "guard_changed" and not result["data"]["input_sent"]
        assert not desktop.events and desktop.cursor == (-39, 2)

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
    reads = []

    def read(*_):
        reads.append(True)
        return "Iron Cap\nArmour: 90"

    monkeypatch.setattr(item_evidence, "_read_crop", read)

    async def scenario(observe, call):
        for require in (True, False):
            desktop.pixels[5:16, 14:26] = 0
            result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                   points=[dict(id="a", x=6, y=10)], capture_tooltips=True, delay_ms=0,
                                   guard_mode="off", require_tooltip_match=require)
            row, = result["data"]["results"]
            assert row["image_status"] == "ok" and row["usable"] is not require
            if require:
                assert row["status"] == "tooltip_mismatch" and row["tooltip_conflict"] == "title"
                assert "text_ref" not in row
            else:
                assert row["text"] == ITEM and "tooltip_conflict" not in row
                assert row["confirmation"] == ("fresh_copy" if owner == "ownerless" else "pid_matched")
        assert reads == [True] and desktop.events == [("ctrl", "c")] * 2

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


class CardSeries(Stash):
    slots = tuple((45 + 22 * (i % 4), 210 + 8 * (i // 4)) for i in range(20))

    def show(self, index):
        self.pixels[:] = self.clean
        self.pixels[14:194, :235] = 9
        self.pixels[14, :235] = 205
        self.pixels[25:37, 60 + index:185:3] = 203
        self.pixels[46:53, 50:52] = (80, 0, 0)
        for y in (90, 115, 142, 172):
            self.pixels[y:y + 9, 24:208:3] = 173

    def move_to(self, x, y, duration):
        current = self.cursor
        Desktop.move_to(self, x, y, duration)
        point = x + 40, y
        self.moves.append(point)
        if point in self.slots:
            if current != self.cursor:
                self.show(self.slots.index(point))
        else:
            self.pixels[:] = self.clean


@pytest.mark.parametrize("change", ["settles", "glyph", "dim_glyph", "control", "patch", "ambiguous_delivery"])
def test_copy_settling_does_not_hide_item_or_control_drift(change):
    desktop = CardSeries()
    desktop.response = "ownerless"
    copied = {}
    copy = desktop.hotkey

    def hotkey(*keys):
        point = desktop.cursor
        if point not in copied:
            index = desktop.slots.index((point[0] + 40, point[1]))
            desktop.copy = ITEM.replace("Quiet Pace", f"Quiet Pace {index}")
            copied[point] = desktop.copy
            copy(*keys)
            panel = desktop.pixels[14:194, :235]
            panel[:] = (panel * .84).astype(np.uint8)
            if change == "glyph":
                desktop.pixels[26:35, 83:85] = 215
            elif change == "dim_glyph":
                desktop.pixels[46:53, 50:52] = (0, 67, 0)
            elif change == "control":
                desktop.pixels[21:25, 520:523] = 140
            elif change == "patch":
                desktop.pixels[point[1] - 1:point[1] + 2, point[0] + 40] = 140
            elif change == "ambiguous_delivery":
                raise ActionDeliveryError(requested=4, inserted=2, stage="hotkey")
        else:
            copy(*keys)

    desktop.hotkey = hotkey

    async def scenario(observe, call):
        points = [dict(id=f"slot{i}", x=x, y=y) for i, (x, y) in enumerate(desktop.slots)]
        frame_id = (await observe())["frame_id"]
        result, _ = await call("inspect_many", frame_id=frame_id, points=points, guard=CONTROL,
                               timeout_ms=0, delay_ms=0, compact=True)
        data = result["data"]
        if change == "settles":
            assert result["status"] == "ok" and data["confirmed_indices"] == list(range(20)), result
            assert all(r["confirmation"] == "repeat_copy_confirmed" and not r["owner_verified"]
                       for r in data["results"])
            assert desktop.events == [("ctrl", "c")] * 40
            details, _ = await call("operation_results", frame_id=frame_id, refs=data["confirmed_refs"],
                                    control_lease_token=desktop.token)
            assert [r["text"] for r in details["data"]["results"]] == list(copied.values())
        else:
            assert result["status"] == "error" and not data["confirmed_refs"], result
            assert desktop.events == [("ctrl", "c")] and len(desktop.moves) == 1
            if change != "ambiguous_delivery":
                reason = {"glyph": "tooltip_changed", "dim_glyph": "tooltip_changed", "control": "control_changed",
                          "patch": "item_patch_changed"}
                assert result["error"] == "guard_changed" and data["suspected_reason"] == reason[change]
                assert data["last_confirmed_step"] == "copy_sent"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("drift", ["none", "guard", "exposed_patch", "covered_guard"])
def test_initial_card_parks_before_copy_without_adopting_exposed_drift(drift):
    desktop = CardSeries()
    desktop.response = "normal"
    x, y = desktop.slots[0]
    desktop.cursor = (x - 40, y)
    # An existing card next to slot 0, below the explicit controls and
    # partly over other scan points. Its removal is part of preflight.
    desktop.pixels[64:216, 57:228] = 9
    desktop.pixels[64, 57:228] = 205
    desktop.pixels[75:87, 75:185:3] = 203
    desktop.pixels[130:206:4, 64:208:3] = 173
    move = desktop.move_to

    def drift_on_park(*args):
        move(*args)
        if len(desktop.moves) == 1:
            if drift == "guard":
                desktop.pixels[35:37, 188:196] = 37
            elif drift == "exposed_patch":
                desktop.pixels[y, x - 1:x + 2] = 231

    desktop.move_to = drift_on_park

    async def scenario(observe, call):
        points = [dict(id=f"slot{i}", x=x, y=y) for i, (x, y) in enumerate(desktop.slots[:2])]
        frame_id = (await observe())["frame_id"]
        guard = rect(65, 70, 14, 4) if drift == "covered_guard" else CONTROL
        result, _ = await call("inspect_many", frame_id=frame_id, guard=guard,
                               points=points, timeout_ms=0, compact=True)
        if drift == "none":
            data = result["data"]
            assert data["initial_tooltip_cleared"] and data["confirmed_indices"] == [0, 1], result
            assert desktop.moves[0] not in desktop.slots and desktop.events == [("ctrl", "c")] * 2
            before = len(desktop.moves)
            clean_id = (await observe())["frame_id"]
            resumed, _ = await call("inspect_many", frame_id=clean_id, guard=CONTROL, points=points,
                                    timeout_ms=0, compact=True, resume_id=data["resume_id"])
            assert resumed["data"]["confirmed_refs"] == data["confirmed_refs"]
            assert not resumed["data"]["input_sent"] and len(desktop.moves) == before
        elif drift == "covered_guard":
            assert result["error"] == "tooltip_overlap" and not desktop.events and not desktop.moves, result
        else:
            assert result["error"] == "guard_changed" and not desktop.events and len(desktop.moves) == 1, result

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("case", ["stable", "drift", "missing_title"])
def test_hover_reads_decorated_text_rows_but_only_releases_stable_evidence(case):
    desktop = CardSeries()
    desktop.response = "normal"
    reads = 0

    def recognize(pixels, **_):
        nonlocal reads
        reads += 1
        if pixels.shape[0] < 24:
            return {"available": True, "text": "Тихий шаг" if case != "missing_title" else "Другое имя",
                    "confidence": .95}
        # The wide ornamental border is removed, exposing detached text rows.
        # Unmodified pixels are used for revalidation and the image fallback.
        ink = pixels.max(axis=2) > 100
        separable = pixels.shape[1] > 235 and not ink[0].any() and ink.any()
        if case == "drift":
            desktop.pixels[26:35, 83:85] = 235
        return {"available": True, "text": "Тихий шаг\n+15%" if reads == 1 else "не точное имя",
                "confidence": .95 if separable and reads == 1 else .4}

    desktop.extra_backends = {"region_ocr": recognize}

    async def scenario(observe, call):
        points = [dict(id=id_, x=x, y=y) for id_, (x, y) in
                  zip(("confirmed", "uncertain", "missing"), (*desktop.slots[:2], (42, 271)), strict=True)]
        frame_id = (await observe())["frame_id"]
        result, _ = await call("hover_scan", frame_id=frame_id, guard=rect(515, 22), points=points,
                               delay_ms=0, timeout_ms=100)
        data = result["data"]
        assert not desktop.events
        if case == "drift":
            assert result["error"] == "tooltip_changed" and data["processed"] == 0, result
        elif case == "missing_title":
            first = data["results"][0]
            assert not first["usable"] and first["status"] == "unconfirmed" and first["image_ref"], result
        else:
            confirmed, unsure, missing = data["results"]
            assert confirmed["usable"] and confirmed["name"] == "Тихий шаг" and confirmed["value"] == 15
            assert "image_ref" not in confirmed
            assert unsure["status"] == "unconfirmed" and unsure["image_status"] == "ok"
            assert missing["status"] == "unverified" and "image_ref" not in missing
            assert "не точное имя" not in str(data) and reads == 3
            details, _ = await call("operation_results", frame_id=frame_id,
                                    refs=[r["result_ref"] for r in data["results"]],
                                    control_lease_token=desktop.token)
            assert [r["status"] for r in details["data"]["results"]] == ["ok", "unconfirmed", "unverified"]

    run(desktop, scenario, "poe2")


def test_clipboard_revision_during_hover_is_not_a_fresh_copy():
    desktop = Stash("sequence")

    async def scenario(observe, call):
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], **POINT,
                               guard=CONTROL, timeout_ms=0)
        assert result["error"] == "clipboard_sequence_changed", result
        assert not desktop.events and "Quiet Pace" not in str(result)

    run(desktop, scenario, "poe2")
