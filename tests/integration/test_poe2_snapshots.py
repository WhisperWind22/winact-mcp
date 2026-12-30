"""PoE 2 profile tools exercise real checked input against an in-memory desktop."""

from hashlib import sha256

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import GUARD, ITEM, _TransferDesktop, rect, run
from winact_mcp.extensions.poe2_readings import STAT_FIELDS
from winact_mcp.ocr.reading import OCRReading
from winact_mcp.state.frames import Rectangle


_CHARACTER = rect(3, 1, 1, 1)
_SET = rect(4, 1, 1, 1)
_EVASION = rect(5, 1, 1, 1)
_CONTROLS = {
    key: {"region": rect(25 + i, 1, 1, 1),
          "samples": {"on": rect(25 + i * 2, 3, 1, 1), "off": rect(26 + i * 2, 3, 1, 1)}}
    for i, key in enumerate(("i", "ii"))
}
_CHAR_LAYOUT = dict(title=_CHARACTER, fields={"active_weapon_set": _SET, "evasion_percent": _EVASION},
                    weapon_set_controls=_CONTROLS)


def _draw_controls(pixels, active):
    pixels[3, 25:29] = np.arange(201, 205)[:, None]
    pixels[1, 25] = (201, 202)[active]
    pixels[1, 26] = (204, 203)[active]


def _reader(monkeypatch, labels):
    def read(_context, pixels, **kwargs):
        text = labels.get(int(pixels[0, 0, 0]))
        if text and not kwargs.get("preserve_lines"):
            text = " ".join(text.split())
        return OCRReading(text, text, .95 if text else .45, "confirmed" if text else "uncertain", "fixture")

    monkeypatch.setattr("winact_mcp.ocr.reading.read_crop", read)


def _args(desktop, frame):
    return dict(frame_id=frame["frame_id"], control_lease_token=desktop.token, guard=GUARD, response_mode="full")


class Wardrobe(GestureDesktop):
    def __init__(self, active=0):
        super().__init__()
        self.tool_profile = "poe2"
        self.sets = [22, 23]
        self.active = active
        self.pixels[1, 3] = 20
        self.pixels[1, 4] = (21, 24)[active]
        self.pixels[1, 5] = self.sets[active]
        _draw_controls(self.pixels, self.active)

    def key_up(self, key):
        super().key_up(key)
        if key == "x":
            self.active ^= 1
            self.pixels[1, 4] = (21, 24)[self.active]
            self.pixels[1, 5] = self.sets[self.active]
            _draw_controls(self.pixels, self.active)


@pytest.mark.parametrize("original", [0, 1])
def test_character_snapshots_compare_both_weapon_sets_and_restore_once(monkeypatch, original):
    _reader(monkeypatch, {20: "Персонаж", 21: "I", 24: "II", 22: "Уклонение: 50%", 23: "49%"})
    desktop = Wardrobe(original)
    order = ("I", "II") if original == 0 else ("II", "I")

    async def scenario(observe, call):
        frame = await observe()
        result, _ = await call("poe2_character_snapshot", **_args(desktop, frame), layout=_CHAR_LAYOUT,
                               check_weapon_sets=list(order), constraints={"minimum_evasion_percent": 50})
        data = result["data"]
        assert result["status"] == "ok", result
        assert data["constraints_passed"] is False
        assert [violation["weapon_set"] for violation in data["violations"]] == ["II"]
        assert data["weapon_sets"]["I"]["name"] is None
        assert data["weapon_sets"]["I"]["weapon_set_states"] == {"I": True, "II": False}
        assert data["weapon_sets"]["II"]["weapon_set_states"] == {"I": False, "II": True}
        assert data["original_weapon_set"] == order[0] and data["original_set_restored"] and desktop.active == original
        assert desktop.events == [("key_down", "x"), ("key_up", "x")] * 2
        replay, _ = await call("poe2_character_snapshot", **_args(desktop, frame), layout=_CHAR_LAYOUT)
        assert replay["error"] == "stale_frame"

    run(desktop, scenario, "poe2")


def test_character_does_not_toggle_again_when_window_changes_during_swap(monkeypatch):
    _reader(monkeypatch, {20: "Character", 21: "I", 24: "II", 22: "50%", 23: "49%"})
    desktop = Wardrobe()
    release = desktop.key_up

    def change_window(key):
        release(key)
        desktop.window["hwnd"] = 11

    desktop.key_up = change_window

    async def scenario(observe, call):
        result, _ = await call("poe2_character_snapshot", **_args(desktop, await observe()), layout=_CHAR_LAYOUT,
                               check_weapon_sets=["I", "II"])
        assert result["error"] == "target_mismatch"
        assert result["data"]["original_set_restored"] is False
        assert desktop.events == [("key_down", "x"), ("key_up", "x")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize(("numeric", "generic", "value"), [
    (("49%", 49, .95, "confirmed"), "50%", 49),
    (("49%", None, .45, "uncertain"), "Уклонение: 50%", None),
    (("49 ?", None, .45, "uncertain"), "50%", None),
    (("Уклонение: 50%", None, .45, "uncertain"), "Уклонение: 50%", 50),
])
def test_character_percentage_requires_confirmed_number_or_labelled_field(monkeypatch, numeric, generic, value):
    desktop = Wardrobe()

    def read(_context, pixels, *, kind, **kwargs):
        mark = int(pixels[0, 0, 0])
        if mark == 22 and kind == "percent":
            return OCRReading(*numeric, "fixture")
        text = {20: "Персонаж", 21: "I", 22: generic}.get(mark)
        return OCRReading(text, text, .95, "confirmed", "fixture")

    monkeypatch.setattr("winact_mcp.ocr.reading.read_crop", read)

    async def scenario(observe, call):
        result, _ = await call("poe2_character_snapshot", **_args(desktop, await observe()), layout=_CHAR_LAYOUT)
        assert result["status"] == "ok", result
        assert result["data"]["weapon_sets"]["I"]["evasion_percent"] == value

    run(desktop, scenario, "poe2")


class SkillsDesktop(GestureDesktop):
    def __init__(self):
        super().__init__()
        self.tool_profile = "poe2"
        self.pixels[5, 2:6] = np.arange(31, 35)[:, None]  # exact indicator exemplars
        self.pixels[5, 6] = 40
        self.page = 1
        self.draw_page()

    def draw_page(self):
        self.pixels[5, 1] = 31 + self.page
        self.pixels[9:18, 4:7] = 0
        for i in range(5):
            self.pixels[9 + 2 * i, 4] = 50 + i + 2 * self.page
            self.pixels[9 + 2 * i, 5] = 70 if i + 2 * self.page != 7 else 71
            self.pixels[9 + 2 * i, 6] = 72

    def wheel_step(self, direction, modifiers):
        self.events.append(direction)
        self.page = min(2, self.page + 1) if direction == "down" else max(0, self.page - 1)
        self.draw_page()


def test_skills_one_request_covers_nine_instances_and_reports_inactive_skill(monkeypatch):
    desktop = SkillsDesktop()
    labels = {40: "Skills", 70: "Enabled", 71: "Disabled", 72: "Volley\nPierce",
              **{50 + i: f"Skill {i}" for i in range(9)}}
    _reader(monkeypatch, labels)

    async def scenario(observe, call):
        result, _ = await call("poe2_skills_snapshot", **_args(desktop, await observe()), layout={
            "title": rect(6, 5, 1, 1), "scroll_target": rect(20, 16, 1, 1),
            "scroll_state": {"region": rect(1, 5, 1, 1), "samples": {
                key: rect(2 + i, 5, 1, 1) for i, key in enumerate(("top", "middle", "bottom", "all"))}},
            "rows": [{"fields": {"skill": rect(4, 9 + 2 * i, 1, 1), "enabled": rect(5, 9 + 2 * i, 1, 1),
                                  "supports": rect(6, 9 + 2 * i, 1, 1)}} for i in range(5)], "expected_skills": 9,
            "max_scrolls": 32,
        })
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["coverage_verified"] and data["nonworking"] == [7]
        assert [row["skill"] for row in data["skills"]] == [f"Skill {i}" for i in range(9)]
        assert data["skills"][0]["supports"] == ["Volley", "Pierce"]
        assert "mana_cost" in data["skills"][0]["unconfirmed"]
        assert desktop.events == ["up", "down", "down"]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize(('changed', 'expected'), [(False, -11), (True, None)])
def test_scroll_matches_resampled_rows_but_rejects_a_different_glyph(changed, expected):
    from winact_mcp.extensions.poe2_snapshots import _displacement
    from winact_mcp.state.frames import Rectangle

    view = Rectangle(**rect(0, 4, 48, 74))
    boxes = [Rectangle(**rect(3, y, 34, 10)) for y in (9, 26, 43, 60)]
    before = np.full((82, 48, 3), 20, dtype=np.uint8)
    for i, box in enumerate(boxes):
        y = box.top
        before[y + 3:y + 8, 9+3*i:12+3*i] = 195
        before[y + 2:y + 5, 16+i:24+i] = 148
    after = np.full_like(before, 20)
    after[:-11] = before[11:]
    # Rerender the same strokes at a fractional pixel, without an exact
    # copied patch. The first row is clipped by the scrolling viewport.
    after[1:] = (.9 * after[1:] + .1 * after[:-1]).astype(np.uint8)
    if changed:
        after[43-11+3:43-11+8, 15:18] = 20
    assert _displacement(before, after, boxes, view, "down") == expected


class PixelScrollSkillsDesktop(GestureDesktop):
    tool_profile = "poe2"
    offsets = (0, 3, 9, 14, 18)

    def __init__(self, case):
        super().__init__()
        self.pixels.fill(0)
        self.pixels[4, 6] = 40
        self.case = case
        self.page = 0 if case in {"stationary", "ambiguous", "lost_panel"} else 1
        self.draw_page()

    def draw_page(self):
        shift = 0 if self.case == "stationary" else self.offsets[self.page]
        self.pixels[6:22, 4:7] = 0
        for index in range(9):
            y = 6 + index * 4 - shift
            if 6 <= y and y + 2 <= 22:
                # Two distinct instances render exactly the same name.
                code = 52 if index == 3 or self.case == "ambiguous" else 50 + index
                self.pixels[y, 4] = code
                self.pixels[y + 1, 5] = 95
                disabled = index == 7 or (self.case == "enabled_conflict" and index == 4 and self.page == 2)
                self.pixels[y, 6] = 71 if disabled else 72 if index == 8 else 70
        self.pixels[4:22, 28:30] = (10, 10, 10)
        thumb = 4 + self.page * 3
        self.pixels[thumb:thumb + 6, 28] = 30
        self.pixels[thumb:thumb + 6, 29] = 31

    def wheel_step(self, direction, modifiers):
        self.events.append(direction)
        self.page += 1 if direction == "down" else -1
        self.draw_page()
        if self.case == "lost_panel":
            self.pixels[4, 6] = 0


@pytest.mark.parametrize("case", [
    "complete", "unreadable", "enabled_unknown", "enabled_conflict", "stationary", "ambiguous", "lost_panel",
])
def test_skill_pages_follow_pixel_displacement_not_slots_or_names(monkeypatch, case):
    desktop = PixelScrollSkillsDesktop(case)
    labels = {40: "Skills", 70: "Enabled", 71: "Disabled", **{50 + i: f"Skill {i}" for i in range(9)}}
    if case == "unreadable":
        del labels[56]
    if case != "enabled_unknown":
        labels[72] = "Enabled"
    _reader(monkeypatch, labels)

    async def scenario(observe, call):
        blocked = case in {"stationary", "ambiguous", "lost_panel"}
        phase = 6 if blocked else 7
        result, _ = await call("poe2_skills_snapshot", **_args(desktop, await observe()), layout={
            "title": rect(6, 4, 1, 1), "scroll_target": rect(20, 16, 1, 1),
            "scroll_state": {"track": rect(28, 4, 2, 18), "thumb_sample": rect(28, 5 if blocked else 8, 2, 3)},
            "rows": [{"fields": {"skill": rect(4, phase + 4 * i, 2, 2),
                                  "enabled": rect(6, phase + 4 * i, 1, 1)}} for i in range(4)],
            "expected_skills": 9,
            **({"viewport": rect(4, 6, 3, 16)} if blocked else {}),
        })
        if case == "lost_panel":
            assert result["error"] == "skills_panel_unverified", result
            assert desktop.events == ["down"]
            return
        assert result["status"] == "ok", result
        data = result["data"]
        if blocked:
            assert data["coverage_error"] == "skill_row_displacement_unverified"
            assert not data["coverage_verified"] and data["nonworking"] is None
            assert len(data["skills"]) == 4
            assert desktop.events == ["down"]
            return

        names = [f"Skill {i}" for i in range(9)]
        names[3] = names[2]
        if case == "unreadable":
            names[6] = None
        assert [row["skill"] for row in data["skills"]] == names
        assert data["reached_top"] and data["reached_bottom"]
        assert data["confirmed_nonworking"] == [7]
        assert data["nonworking"] == ([7] if case == "complete" else None)
        if case == "enabled_conflict":
            assert "enabled" in data["skills"][4]["ambiguous_fields"]
        assert data["coverage_verified"] == (case != "unreadable")
        assert data["coverage_error"] == ("skill_row_unreadable" if case == "unreadable" else None)
        assert desktop.events == ["up", "down", "down", "down", "down"]

    run(desktop, scenario, "poe2")


def test_live_passives_export_diff_and_connector_evidence_without_clicking(monkeypatch):
    desktop = GestureDesktop()
    desktop.tool_profile = "poe2"
    desktop.pixels[5, 3:9] = np.arange(20, 26)[:, None]
    labels = {20: "Passive Skill Tree", 21: "allocated", 22: "unallocated", 23: "general", 24: "I",
              25: "connected", 41: "Cold Focus", 42: "15% Cold Damage", 43: "125 gold",
              44: "Evasion", 45: "5% Evasion"}
    _reader(monkeypatch, labels)
    move = desktop.move_to

    def hover(x, y, duration):
        move(x, y, duration)
        desktop.pixels[16, 3:6] = 0
        if (x, y) == (-30, 10):
            desktop.pixels[16, 3:6] = np.arange(41, 44)[:, None]
        elif (x, y) == (-20, 10):
            desktop.pixels[16, 3:5] = np.arange(44, 46)[:, None]

    desktop.move_to = hover
    # The shared tooltip detector has its own contour tests. Here a later
    # observed card must still be associated with the correct hovered node.
    monkeypatch.setattr("winact_mcp.core.tooltip.find_tooltip", lambda *args: Rectangle(**rect(3, 16, 3, 1)))

    async def scenario(observe, call):
        nodes = [
            {"id": key, "hit": rect(x, 10, 1, 1), "allocation": rect(4 + i, 5, 1, 1),
             "tree": rect(6 + i, 5, 1, 1), "name": rect(3, 16, 1, 1), "effects": rect(4, 16, 1, 1)}
            for i, (key, x) in enumerate((("cold", 10), ("evade", 20)))
        ]
        nodes[0]["refund"] = rect(5, 16, 1, 1)
        result, _ = await call("poe2_passive_snapshot", **_args(desktop, await observe()), layout={
            "title": rect(3, 5, 1, 1), "nodes": nodes,
            "edges": [{"first": "cold", "second": "evade", "connection": rect(8, 5, 1, 1)}],
        }, query="evasion", plan=[{"id": "evade", "tree": "I"}])
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["matches"] == ["evade"] and data["edges"][0]["connected"] is True
        assert data["connected_components"]["general"] == [["cold"]]
        assert data["confirmed_nodes"][0]["name"] == "Cold Focus"
        assert data["difference"] == {"add": ["evade"], "remove": ["cold"], "refund_cost": 125, "unknown": []}
        assert desktop.events == []

    run(desktop, scenario, "poe2")


_CANDIDATE = ITEM.replace("Quiet Pace", "Rapid Pace").replace("Level 32", "Level 40, 40 Str")
_OLD = rect(4, 8)
_NEW = rect(12, 8)
_RESERVED = rect(20, 8)
_PROBE = rect(28, 8)
_EMPTY = rect(34, 8)
_SLOTS = {(-34, 10): _OLD, (-26, 10): _NEW, (-18, 10): _RESERVED}
_SKILLS_TITLE = rect(3, 18, 1, 1)


class TrialDesktop(_TransferDesktop, GestureDesktop):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure
        self.tool_profile = "poe2"
        self.cursor = (-10, 10)
        self.active = 0
        self.skill_panel = False
        self.fail_capture = False
        self.original_copies = 0
        self.pixels[8:12, 12:16] = 132
        if failure == "occupied_return":
            self.pixels[8:12, 20:24] = 60
        if failure == "occupied_probe":
            self.held = 132
        self.pixels[1, 3] = 20
        self.pixels[5, 3:5] = np.arange(60, 62)[:, None]
        self.pixels[19, 4:11] = np.arange(65, 72)[:, None]
        self.draw_stats()

    def draw_stats(self):
        self.pixels[1, 4] = (21, 24)[self.active]
        _draw_controls(self.pixels, self.active)
        self.pixels[1, 5] = (23 if self.pixels[8, 4, 0] == 132 else 28) if self.active else 22
        self.pixels[1, 6:20] = 25
        self.pixels[1, 20] = 26  # level
        self.pixels[18, 3] = 62 if self.skill_panel else 0
        self.pixels[5, 2] = 60
        for i, key in enumerate(s for s in STAT_FIELDS if s != "evasion_percent"):
            column = 6 + i
            base = {"fire_resistance": 80, "cold_resistance": 81, "lightning_resistance": 82,
                    "chaos_resistance": 83}.get(key, 25)
            if self.failure == "lost_requirement_bonus" and column == 13 and self.pixels[8, 4, 0] == 0:
                base = 27
            if key == "mana" and self.pixels[8, 4, 0] == 132:
                base = 29
            same_life = key == "life" and (
                self.failure == "same_stat_initial"
                or self.failure == "same_stat_after" and self.pixels[8, 4, 0] == 132
            )
            self.pixels[5, column] = base + (100 if self.active and key != "gold" and not same_life else 0)

    def key_up(self, key):
        self.events.append(("key_up", key))
        if key == "x":
            self.active ^= 1
        elif key == "g":
            self.skill_panel = not self.skill_panel
            if self.failure == "rollback_capture" and sum(e[0] == "click" for e in self.events) == 8:
                self.fail_capture = True
        self.draw_stats()

    def capture(self, **kwargs):
        if self.fail_capture:
            raise RuntimeError("test capture failure during rollback verification")
        return super().capture(**kwargs)

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if self.failure == "late_occupied_return" and self.cursor == (-34, 10) and self.original_copies == 2:
            self.pixels[8:12, 20:24] = 60

    def hotkey(self, *keys):
        box = _SLOTS[self.cursor]
        value = self.pixels[box["top"], box["left"], 0]
        self.copy = {144: ITEM, 132: _CANDIDATE}.get(value)
        if value == 144:
            self.original_copies += 1
        if value == 132 and self.failure == "stale_candidate" and self.pixels[8, 20, 0] == 144:
            self.copy = _CANDIDATE.replace("Rapid Pace", "Stale Pace")
        super().hotkey(*keys)

    def click(self, x, y, **kwargs):
        self.events.append(("click", self.cursor))
        box = _SLOTS[self.cursor]
        crop = self.pixels[8:12, box["left"]:box["left"] + 4]
        if self.held:
            crop[:] = self.held
            self.held = 0
        else:
            if self.failure == "original_stuck":
                return
            self.held = int(crop[0, 0, 0])
            crop[:] = 0
            if self.failure == "untouched_slot_changed":
                self.pixels[8:12, 12:16] = 133
            if self.failure == "lost_sprite" and self.held == 132:
                self.held = 0
        self.draw_stats()


@pytest.mark.parametrize("failure", [
    None, "lost_sprite", "rollback_capture", "lost_requirement_bonus", "same_stat_initial", "same_stat_after",
    "occupied_return", "occupied_probe", "late_occupied_return", "original_stuck", "untouched_slot_changed",
    "stale_candidate",
])
def test_try_equipment_rolls_back_both_items_only_when_cursor_and_slots_are_verified(monkeypatch, failure):
    desktop = TrialDesktop(failure)
    _reader(monkeypatch, {20: "Character", 21: "I", 24: "II", 22: "62%", 23: "47%", 28: "61%",
                          25: "100", 26: "60", 27: "36", 29: "105", 125: "101", 127: "37", 129: "106",
                          62: "Skills", 65: "Shot", 66: "16", 67: "None", 68: "2", 69: "On", 70: "Off", 71: "Enabled",
                          **{i: "75%" for i in range(80, 84)}, **{i: "76%" for i in range(180, 184)}})
    extra_stats = {key: rect(6 + i, 5, 1, 1) for i, key in enumerate(s for s in STAT_FIELDS if s != "evasion_percent")}

    async def scenario(observe, call):
        result, _ = await call("poe2_try_equipment", **_args(desktop, await observe()), options={"timeout_ms": 350},
                               confirm_try_on=True, constraints={"minimum_evasion_percent": 50}, layout={
            "equipped": _OLD, "candidate": _NEW, "return_slot": _RESERVED, "empty_reference": _EMPTY,
            "cursor_probe": _PROBE, "guard": rect(0, 20), "original_fingerprint": sha256(ITEM.encode()).hexdigest(),
            "candidate_fingerprint": sha256(_CANDIDATE.encode()).hexdigest(),
        }, character={**_CHAR_LAYOUT, "fields": {**_CHAR_LAYOUT["fields"], **extra_stats, "level": rect(20, 1, 1, 1)}},
            skills={"title": _SKILLS_TITLE, "scroll_target": rect(20, 18, 1, 1), "expected_skills": 1,
                    "scroll_state": {"region": rect(2, 5, 1, 1),
                                     "samples": {"all": rect(3, 5, 1, 1), "top": rect(4, 5, 1, 1)}},
                    "rows": [{"fields": {key: rect(4 + i, 19, 1, 1) for i, key in enumerate(
                        ("skill", "level", "supports", "free_sockets", "weapon_set_i", "weapon_set_ii", "enabled"))}}]})
        data = result["data"]
        clicks = [event[1] for event in desktop.events if event[0] == "click"]
        assert data["accepted"] is False, result
        if failure in {"occupied_return", "occupied_probe"}:
            error = "trial_slots_unverified" if failure == "occupied_return" else "cursor_or_inventory_unverified"
            assert result["error"] == error and not desktop.events
            assert data["cursor_state"] == "unknown" and data["rollback_verified"] is None
        elif failure in {"original_stuck", "untouched_slot_changed", "stale_candidate", "late_occupied_return"}:
            reason, attempts = {"original_stuck": ("pickup_unverified", 1),
                                "untouched_slot_changed": ("trial_slots_changed", 1),
                                "stale_candidate": ("source_description_mismatch", 2),
                                "late_occupied_return": ("destination_occupied", 0)}[failure]
            assert result["error"] == "rollback_state_unknown" and data["trial_error"] == reason, result
            assert data["manual_inspection_required"] and data["cursor_state"] == "unknown"
            assert not data["rollback_verified"]
            assert clicks == [(-34, 10), (-18, 10)][:attempts]
            if failure in {"untouched_slot_changed", "original_stuck"}:
                assert "continuation_id" not in data["moves"][-1] and desktop.lease.recovery_pending()
        elif failure in {"same_stat_initial", "same_stat_after"}:
            assert result["error"] == "trial_stats_unverified", result
            assert desktop.active == 0 and not desktop.skill_panel and not desktop.held
            assert desktop.pixels[8, [4, 12, 20], 0].tolist() == [144, 132, 0]
            toggles = [event for event in desktop.events if event in {("key_down", "x"), ("key_up", "x")}]
            if failure == "same_stat_initial":
                assert not clicks and data["rollback_verified"] is None
                assert toggles == [("key_down", "x"), ("key_up", "x")] * 2
            else:
                assert data["trial_error"] == "trial_stats_unverified" and data["rollback_verified"]
                assert data["original_items_restored"] and data["restored"] == data["before"]
                assert toggles == [("key_down", "x"), ("key_up", "x")] * 8
                assert clicks == [(-34, 10), (-18, 10), (-26, 10), (-34, 10),
                                  (-34, 10), (-26, 10), (-18, 10), (-34, 10)]
        elif failure == "lost_sprite":
            assert result["error"] == "rollback_state_unknown", result
            assert data["rollback_verified"] is False and data["cursor_state"] == "unknown"
            assert clicks == [(-34, 10), (-18, 10), (-26, 10)]
            assert "continuation_id" not in data["moves"][-1] and desktop.lease.recovery_pending()
        elif failure == "rollback_capture":
            assert result["error"] == "operation_unavailable", result
            assert data["rollback_verified"] is False and data["manual_inspection_required"]
            assert data["cursor_state"] == "unknown" and len(clicks) == 8
        elif failure == "lost_requirement_bonus":
            assert data["rollback_verified"] and data["before"]["I"]["strength"] == 100
            assert data["without_original"]["I"]["strength"] == 36
            assert [v["reason"] for v in data["violations"]] == ["item_requirement", "item_requirement"]
            assert clicks == [(-34, 10), (-18, 10), (-18, 10), (-34, 10)]
        else:
            assert result["status"] == "ok", result
            assert data["violations"][0]["weapon_set"] == "II" and data["violations"][0]["after"] == 47
            assert data["changes"]["II"]["evasion_percent"] == {"before": 61, "after": 47, "delta": -14}
            assert data["changes"]["II"]["mana"] == {"before": 101, "after": 106, "delta": 5}
            assert data["rollback_verified"] and desktop.active == 0 and not desktop.skill_panel
            assert clicks == [(-34, 10), (-18, 10), (-26, 10), (-34, 10),
                              (-34, 10), (-26, 10), (-18, 10), (-34, 10)]
            assert desktop.pixels[8, [4, 12, 20], 0].tolist() == [144, 132, 0]

    run(desktop, scenario, "poe2")
