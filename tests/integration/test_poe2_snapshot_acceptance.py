"""Local panel acceptance on synthetic frames: no game captures or native input."""

from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import rect, run
from tests.integration.test_poe2_snapshots import Wardrobe, _args, _CHAR_LAYOUT, _reader
from winact_mcp.extensions import poe2_snapshot_session
from winact_mcp.ocr.reading import OCRReading
from winact_mcp.state.frames import Rectangle


@pytest.mark.parametrize(('width', 'height', 'scale'), [(1920, 1080, 3), (2560, 1440, 4)])
def test_russian_character_stat_crops_follow_observed_native_resolution(width, height, scale):
    desktop = GestureDesktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels = np.zeros((height, width, 3), np.uint8)
    desktop.window['rect'] = rect(-40, 0, width, height)
    crops = [(key, text, 45 + i) for i, (key, text) in enumerate((
        ('fire_resistance', '75%'), ('cold_resistance', '75 %'), ('lightning_resistance', '75%'),
        ('chaos_resistance', '18%'), ('evasion_percent', 'Уклонение: 55%'), ('life', 'Жизнь: 1 200'),
        ('energy_shield', '400'), ('passive_points', 'О'), ('level', 'Уровень: 60'),
    ))]
    fields = {}
    for i, (name, _, mark) in enumerate(crops):
        x, y = (20 + 14 * (i % 3)) * scale, (20 + 12 * (i // 3)) * scale
        fields[name] = rect(x, y, 12 * scale, 7 * scale)
        desktop.pixels[y:y+7*scale, x:x+12*scale] = mark
    title = rect(20 * scale, 8 * scale, 12 * scale, 7 * scale)
    desktop.pixels[8*scale:15*scale, 20*scale:32*scale] = 90
    labels = {mark: text for _, text, mark in crops} | {90: 'Герой'}

    def ocr(pixels, *, language, kind):
        assert language == 'ru' and pixels.shape == (7 * scale, 12 * scale, 3)
        return {'available': True, 'backend': 'fixture', 'confidence': .95,
                'text': labels.get(int(pixels[0, 0, 0]))}

    desktop.extra_backends = {'region_ocr': ocr}

    async def scenario(observe, call):
        # One observation at native coordinates; no display input is sent.
        result, _ = await call('poe2_character_snapshot', **_args(desktop, await observe()), language='ru',
                               layout={'title': title, 'fields': fields})
        assert result['status'] == 'ok', result
        row = result['data']['weapon_sets']['unknown']
        assert [row[name] for name, _, _ in crops] == [75, 75, 75, 18, 55, 1200, 400, None, 60]
        assert row['active_weapon_set'] is None and not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize('case', ['label_only', 'both_on', 'both_off', 'unrecognized', 'ambiguous_after_tap'])
def test_roman_label_never_authorizes_swap_or_speculative_restore(monkeypatch, case):
    desktop = Wardrobe()
    layout = deepcopy(_CHAR_LAYOUT)
    _reader(monkeypatch, {20: 'Герой', 21: 'I', 24: 'II', 22: '50%', 23: '49%'})
    if case == 'label_only':
        del layout['weapon_set_controls']
    elif case == 'both_on':
        desktop.pixels[1, 26] = 203
    elif case == 'both_off':
        desktop.pixels[1, 25] = 202
    elif case == 'unrecognized':
        desktop.pixels[1, 26] = 0
    else:
        release = desktop.key_up

        def ambiguous(key):
            release(key)
            desktop.pixels[1, 25] = 201  # I still appears enabled alongside II.

        desktop.key_up = ambiguous

    async def scenario(observe, call):
        result, _ = await call('poe2_character_snapshot', **_args(desktop, await observe()), layout=layout)
        if case != 'ambiguous_after_tap':
            row = result['data']['weapon_sets']['unknown']
            assert row['reported_weapon_set'] == 'I' and row['active_weapon_set'] is None
        result, _ = await call('poe2_character_snapshot', **_args(desktop, await observe()), layout=layout,
                               check_weapon_sets=['II'])
        data = result['data']
        assert not data['weapon_sets']
        if case == 'ambiguous_after_tap':
            assert result['error'] == 'weapon_swap_unverified'
            assert data['original_set_restored'] is False
            assert desktop.active == 1 and desktop.events == [('key_down', 'x'), ('key_up', 'x')]
        else:
            assert result['error'] == 'weapon_set_unverified' and data['original_weapon_set'] is None
            assert not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize("delayed", [True, False])
def test_weapon_set_stats_need_evidence_separate_from_the_indicators(monkeypatch, delayed):
    desktop = Wardrobe()
    desktop.pixels[1, 7] = 31
    layout = {**_CHAR_LAYOUT, "fields": {**_CHAR_LAYOUT["fields"], "life": rect(7, 1, 1, 1)}}
    _reader(monkeypatch, {20: "Герой", 21: "I", 24: "II", 22: "75%", 23: "25%", 31: "800", 32: "700"})
    monkeypatch.setattr(poe2_snapshot_session, "time", SimpleNamespace(monotonic=lambda: desktop.now))
    release, sleep = desktop.key_up, desktop.sleep
    update_at = None

    def switch(key):
        nonlocal update_at
        stale = desktop.pixels[1, 5].copy()
        release(key)
        if key == "x":
            desktop.pixels[1, 5] = stale
            desktop.pixels[1, 5, 1] += 1  # Color changes, but the delayed numeric text has not repainted.
            desktop.pixels[1, 7] = 31 + desktop.active
            update_at = desktop.now + .22 if delayed else None

    def tick(seconds):
        nonlocal update_at
        sleep(seconds)
        if update_at is not None and desktop.now >= update_at:
            desktop.pixels[1, 5] = desktop.sets[desktop.active]
            update_at = None

    desktop.key_up, desktop.sleep = switch, tick

    async def scenario(observe, call):
        result, _ = await call("poe2_character_snapshot", **_args(desktop, await observe()), layout=layout,
                               check_weapon_sets=["I", "II"],
                               constraints={"minimum_evasion_percent": 50, "minimum_life": 500},
                               options={"timeout_ms": 400})
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["weapon_sets"]["I"]["evasion_percent"] == 75
        assert data["weapon_sets"]["II"]["evasion_percent"] == (25 if delayed else None)
        assert data["weapon_sets"]["II"]["life"] == 700
        assert data["constraints_passed"] is (False if delayed else None)
        if not delayed:
            assert data["unknown_constraints"] == [{"weapon_set": "II", "stat": "evasion_percent"}]
        assert data["original_set_restored"] and desktop.active == 0
        assert desktop.events == [("key_down", "x"), ("key_up", "x")] * 2

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("repaint", [True, False])
def test_weapon_set_points_do_not_follow_the_selector_without_a_repaint(monkeypatch, repaint):
    desktop = Wardrobe()
    desktop.pixels[1, 7] = 31
    layout = {**_CHAR_LAYOUT, "fields": {**_CHAR_LAYOUT["fields"], "weapon_set_points": rect(7, 1, 1, 1)}}
    _reader(monkeypatch, {20: "Герой", 21: "I", 24: "II", 22: "75%", 23: "25%",
                          31: "Очки комплектов оружия: 6", 32: "Очки комплектов оружия: 2"})
    monkeypatch.setattr(poe2_snapshot_session, "time", SimpleNamespace(monotonic=lambda: desktop.now))
    release, sleep = desktop.key_up, desktop.sleep
    update_at = None

    def switch(key):
        nonlocal update_at
        release(key)
        if key == "x" and repaint:
            update_at = desktop.now + .30

    def tick(seconds):
        nonlocal update_at
        sleep(seconds)
        if update_at is not None and desktop.now >= update_at:
            desktop.pixels[1, 7] = 31 + desktop.active
            update_at = None

    desktop.key_up, desktop.sleep = switch, tick

    async def scenario(observe, call):
        result, _ = await call("poe2_character_snapshot", **_args(desktop, await observe()), layout=layout,
                               check_weapon_sets=["I", "II"], options={"timeout_ms": 500})
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["weapon_sets"]["I"]["weapon_set_points"] == 6
        assert data["weapon_sets"]["II"]["weapon_set_points"] == (2 if repaint else None)
        assert ("weapon_set_points" in data["unconfirmed"]["II"]) is not repaint
        assert data["original_set_restored"] and desktop.active == 0
        assert desktop.pixels[1, 7, 0] == 31
        assert desktop.events == [("key_down", "x"), ("key_up", "x")] * 2

    run(desktop, scenario, "poe2")


def test_timed_out_weapon_toggle_is_not_reported_as_restored(monkeypatch):
    desktop = Wardrobe()
    _reader(monkeypatch, {20: "Герой", 21: "I", 22: "75%"})
    monkeypatch.setattr(poe2_snapshot_session, "time", SimpleNamespace(monotonic=lambda: desktop.now))
    apply = desktop.key_up

    def queue(key):
        # The backend delivered X but PoE has not applied it yet.
        desktop.events.append(("key_up", key))

    desktop.key_up = queue

    async def scenario(observe, call):
        result, _ = await call("poe2_character_snapshot", **_args(desktop, await observe()), layout=_CHAR_LAYOUT,
                               check_weapon_sets=["II"], options={"timeout_ms": 350})
        assert result["error"] == "panel_effect_unverified", result
        data = result["data"]
        assert data["input_sent"] and data["original_set_restored"] is False
        assert desktop.events == [("key_down", "x"), ("key_up", "x")]
        apply("x")
        assert desktop.active == 1

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize('missing', [None, 17])
def test_thirty_visible_passive_nodes_are_individually_accounted_for(monkeypatch, missing):
    desktop = GestureDesktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels = np.zeros((42, 110, 3), np.uint8)
    desktop.window['rect'] = rect(-40, 0, 110, 42)
    desktop.pixels[5, 3] = 20
    desktop.pixels[5, 4] = 21
    desktop.pixels[5, 5] = 22
    desktop.pixels[5, 6] = 23
    _reader(monkeypatch, {20: 'Пассивные умения', 21: 'allocated', 22: 'general', 23: 'connected',
                          **{80 + i: f'Узел {i + 1}' for i in range(30)}, 120: '5% урона', 121: '100 gold'})
    move = desktop.move_to
    targets = {(-30 + i * 3, 10): i for i in range(30)}

    def hover(x, y, duration):
        move(x, y, duration)
        desktop.pixels[18, 3:6] = 0
        if (index := targets.get((x, y))) is not None and index != missing:
            desktop.pixels[18, 3] = 80 + index
            desktop.pixels[18, 4] = 120
            desktop.pixels[18, 5] = 121

    desktop.move_to = hover
    monkeypatch.setattr('winact_mcp.core.tooltip.find_tooltip', lambda *_: Rectangle(**rect(3, 18, 3, 1)))
    nodes = [{'id': f'n{i:02}', 'hit': rect(10 + i * 3, 10, 1, 1), 'allocation': rect(4, 5, 1, 1),
              'tree': rect(5, 5, 1, 1), 'name': rect(3, 18, 1, 1), 'effects': rect(4, 18, 1, 1),
              'refund': rect(5, 18, 1, 1)} for i in range(30)]
    edges = [{'first': a['id'], 'second': b['id'], 'connection': rect(6, 5, 1, 1)}
             for a, b in zip(nodes, nodes[1:])]

    async def scenario(observe, call):
        result, _ = await call('poe2_passive_snapshot', **_args(desktop, await observe()),
                               options={'timeout_ms': 350}, layout={'title': rect(3, 5, 1, 1), 'nodes': nodes,
                                                                  'edges': edges},
                               plan=[{"id": "n00", "tree": "general"}, {"id": "n17", "tree": "I"}])
        assert result['status'] == 'ok', result
        data = result['data']
        assert len(data['nodes']) == 30 and len(data['confirmed_nodes']) == (30 if missing is None else 29)
        assert data['scope'] == 'visible_nodes_only' and data['unconfirmed'] == ([] if missing is None else ['n17'])
        assert [row['name'] for row in data['nodes']] == [None if i == missing else f'Узел {i+1}' for i in range(30)]
        assert all(edge["connected"] is (None if missing is not None and "n17" in (edge["first"], edge["second"])
                                        else True) for edge in data["edges"])
        groups = data["connected_components"]["general"]
        assert set().union(*map(set, groups)) == {f"n{i:02}" for i in range(30) if i != missing}
        assert len(groups) == (1 if missing is None else 2)
        assert data["difference"] == {
            "add": ["n17"] if missing is None else [],
            "remove": [f"n{i:02}" for i in range(1, 30) if i != missing],
            "unknown": [] if missing is None else ["n17"], "refund_cost": 2900 if missing is None else None,
        }
        assert list(targets) == [point for point in desktop.moves if point in targets]
        assert desktop.cursor == (-38, 2) and not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize("count, support, covered", [(None, "Нет", False), (1, ";;", True), (1, "Нет", True)])
def test_unscrolled_skill_rows_require_a_count_and_keep_partial_supports(monkeypatch, count, support, covered):
    desktop = GestureDesktop()
    desktop.tool_profile = "poe2"
    desktop.pixels[5, 2:8] = np.arange(40, 46)[:, None]
    # Other visible content need not be represented by the single supplied crop.
    desktop.pixels[9, 5] = 46 if count is None else 0
    _reader(monkeypatch, {42: "Умения", 43: "Учебный удар", 44: "Доступно", 45: support, 46: "Скрытая строка"})

    async def scenario(observe, call):
        result, _ = await call("poe2_skills_snapshot", **_args(desktop, await observe()), layout={
            "title": rect(4, 5, 1, 1), "scroll_target": rect(10, 18, 1, 1),
            "scroll_state": {"region": rect(2, 5, 1, 1),
                             "samples": {"all": rect(2, 5, 1, 1), "top": rect(3, 5, 1, 1)}},
            "rows": [{"fields": {"skill": rect(5, 5, 1, 1), "enabled": rect(6, 5, 1, 1),
                                 "supports": rect(7, 5, 1, 1)}}], "expected_skills": count, "viewport": rect(5, 5, 4, 6),
        })
        assert result["status"] == "ok", result
        data = result["data"]
        row, = data["skills"]
        assert row["supports"] == (None if support == ";;" else [])
        assert ("supports" in row["unconfirmed"]) is (support == ";;")
        assert data["coverage_verified"] is covered and data["nonworking"] == ([] if covered else None)
        assert not desktop.events

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("tooltip", [None, "Недоступно"])
def test_skill_tooltip_unreadable_does_not_override_the_row_but_conflict_does(monkeypatch, tooltip):
    desktop = GestureDesktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels[5, 3:8] = np.arange(40, 45)[:, None]
    _reader(monkeypatch, {40: 'Умения', 44: 'Умение', 45: 'Доступно', 46: tooltip})
    desktop.pixels[5, 2] = 41
    desktop.pixels[10, 5] = 45
    move = desktop.move_to

    def hover(x, y, duration):
        move(x, y, duration)
        desktop.pixels[16, 4:6] = (0, 0, 0)
        if (x, y) == (-30, 10):
            desktop.pixels[16, 4] = 44
            desktop.pixels[16, 5] = 46

    desktop.move_to = hover
    monkeypatch.setattr('winact_mcp.core.tooltip.find_tooltip', lambda *_: Rectangle(**rect(4, 16, 2, 1)))

    async def scenario(observe, call):
        result, _ = await call('poe2_skills_snapshot', **_args(desktop, await observe()), layout={
            'title': rect(3, 5, 1, 1), 'scroll_target': rect(10, 18, 1, 1),
            'scroll_state': {'region': rect(2, 5, 1, 1),
                             'samples': {'all': rect(4, 5, 1, 1), 'top': rect(5, 5, 1, 1)}},
            'rows': [{'fields': {'skill': rect(7, 5, 1, 1), 'enabled': rect(5, 10, 1, 1)},
                      'hover': rect(10, 10, 1, 1),
                      'tooltip': {'skill': rect(4, 16, 1, 1), 'enabled': rect(5, 16, 1, 1)}}],
            'expected_skills': 1,
        })
        assert result['status'] == 'ok', result
        row, = result['data']['skills']
        if tooltip is None:
            assert row['enabled'] is True and result['data']['nonworking'] == []
        else:
            assert row['enabled'] is None and row['ambiguous_fields'] == ['enabled']
            assert result['data']['nonworking'] is None

    run(desktop, scenario, 'poe2')


class ScrollingSkills(GestureDesktop):
    tool_profile = 'poe2'

    def __init__(self, case):
        super().__init__()
        self.case = case
        self.page = 0
        self.window['rect'] = rect(-40, 0, 128, 290)
        self.pixels = np.zeros((290, 128, 3), np.uint8)
        self.pixels[4, 6] = 40
        self.draw()

    def draw(self):
        self.pixels[12:282, 4:80] = 0
        for i in range(14):
            y = 12 + 36 * i - 71 * self.page
            if y < 12 or y + 10 > 282:
                continue
            self.pixels[y, 4] = 50 + i  # OCR fixture's synthetic name marker.
            if self.case == 'weak_changed_stroke' and i == 4:
                self.pixels[y+2:y+8, 14:17] = 33 if self.page == 0 else 0
                self.pixels[y+2:y+6, 29:35] = 28
            else:
                self.pixels[y+2:y+8, 10+i:13+i] = 210 + self.page
                self.pixels[y+2:y+6, 29:35] = 140 - self.page
                if self.case == 'changed_stroke' and self.page > 0 and i == 4:
                    self.pixels[y+2:y+8, 14:17] = 0
            self.pixels[y, [44, 50, 56, 62, 68]] = np.array([
                101 if i == 6 else 100, 102 if i == 8 else 103,
                105 if i == 7 else 104, 110, 111 if i == 2 else 110,
            ])[:, None]
        self.pixels[12:282, 90:92] = 10
        thumb = 12 + self.page * 80
        self.pixels[thumb:thumb+30, 90:92] = 220

    def wheel_step(self, direction, modifiers):
        self.events.append(direction)
        self.page += 1 if direction == 'down' else -1
        self.draw()


@pytest.mark.parametrize('case', ['complete', 'unreadable', 'changed_stroke', 'weak_changed_stroke'])
def test_fourteen_skill_rows_follow_minus_71_instead_of_guessing_pixels_or_ocr(monkeypatch, case):
    desktop = ScrollingSkills(case)
    labels = {40: 'Умения', 100: 'Уровень: 17', 101: '18', 102: 'Без поддержки',
              103: 'Поддержки:\nДополнительный удар\nПронизывание', 104: 'Доступно', 105: 'Недоступно',
              110: 'Вкл', 111: 'Выкл', **{50 + i: f'Умение {i+1}' for i in range(14)}}
    if case == 'unreadable':
        del labels[56]

    def read(_context, pixels, *, kind, **kwargs):
        mark = int(pixels[0, 0, 0])
        text = labels.get(mark)
        weak = mark == 101 and kind == 'number' or text is None
        return OCRReading(text, None if weak else text, .4 if weak else .95,
                          'uncertain' if weak else 'confirmed', 'fixture')

    monkeypatch.setattr('winact_mcp.ocr.reading.read_crop', read)

    async def scenario(observe, call):
        rows = [{'fields': {key: rect(x, 12 + 36 * i, w, h) for key, x, w, h in (
            ('skill', 4, 34, 10), ('level', 44, 1, 1), ('supports', 50, 1, 1), ('enabled', 56, 1, 1),
            ('weapon_set_i', 62, 1, 1), ('weapon_set_ii', 68, 1, 1),
        )}} for i in range(8)]
        result, _ = await call('poe2_skills_snapshot', **_args(desktop, await observe()), layout={
            'title': rect(6, 4, 1, 1), 'scroll_target': rect(78, 30, 1, 1),
            'scroll_state': {'track': rect(90, 12, 2, 270), 'thumb_sample': rect(90, 18, 2, 4)},
            'rows': rows, 'expected_skills': 14, 'viewport': rect(4, 12, 76, 270),
        })
        assert result['status'] == 'ok', result
        data = result['data']
        if case.endswith('changed_stroke'):
            assert data['coverage_error'] == 'skill_row_displacement_unverified'
            assert data['scroll_displacements_px'] == [] and len(data['skills']) == 8
            assert not data['coverage_verified'] and data['nonworking'] is None and desktop.events == ['down']
            return
        skills = data['skills']
        assert data['scroll_displacements_px'] == [-71] * 3 and desktop.events == ['down'] * 3
        assert data['reached_top'] and data['reached_bottom'] and len(skills) == 14
        assert skills[6]['level'] is None and skills[5]['level'] == 17
        assert skills[0]['supports'] == ['Дополнительный удар', 'Пронизывание'] and skills[8]['supports'] == []
        assert skills[2]['weapon_sets'] == ['I'] and skills[3]['weapon_sets'] == ['I', 'II']
        assert data['confirmed_nonworking'] == [7]
        if case == 'unreadable':
            assert skills[6]['skill'] is None and data['coverage_error'] == 'skill_row_unreadable'
            assert not data['coverage_verified'] and data['nonworking'] is None
        else:
            assert [row['skill'] for row in skills] == [f'Умение {i+1}' for i in range(14)]
            assert data['coverage_verified'] and data['nonworking'] == [7]

    run(desktop, scenario, 'poe2')
