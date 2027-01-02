"""Current-frame named regions and Russian titles through the PoE 2 tools."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import GUARD, Desktop, rect, run
from tests.integration.test_poe2_snapshots import Wardrobe, _CHAR_LAYOUT
from winact_mcp.core import vision_calibration
from winact_mcp.ocr.reading import OCRReading
from winact_mcp.state.frames import Rectangle
from winact_mcp.tools.context import ToolContext


PANELS = {
    'character': (
        ('Герой', 220, 20, 50),
        ('Жизнь 1200  Мана 350', 40, 165, 260),
        ('Энергетический щит', 310, 165, 100),
        ('400', 350, 186, 20),
        ('Дух 100 Уклонение 55%', 110, 215, 240),
        ('Огонь 75%', 70, 285, 65),
        ('Холод 56%', 190, 285, 65),
        ('Сопротивление молнии', 280, 285, 120),
        ('38%', 325, 305, 26),
        ('Хаос 18%', 365, 340, 56),
    ),
    'skills': (
        ('Умения', 210, 20, 75),
        ('I', 390, 48, 9),
        ('II', 420, 48, 14),
        ('Ледяная стрела', 90, 115, 120),
        ('Быстрый выстрел', 91, 215, 110),
        ('Огненная стена', 90, 315, 115),
        ('Буря', 91, 415, 54),
    ),
    'passives': (
        ('Пассивные умения', 350, 18, 140),
        ('Доступно очков пассивных умений', 590, 22, 170),
        ('4', 770, 22, 12),
    ),
}


def _label(text, x, y, w):
    return text, Rectangle(left=x, top=y, width=w, height=12)


@pytest.mark.parametrize(('panel', 'areas'), [
    ('character', {'stats': (40, 165, 410, 227), 'resistances': (70, 285, 421, 352)}),
    ('skills', {'list': (90, 115, 210, 427), 'weapon_sets': (390, 48, 434, 60)}),
    ('passives', {'points': (590, 22, 782, 34)}),
])
def test_named_panel_uses_current_multicolumn_landmarks_after_resize(panel, areas):
    desktop = Desktop()
    desktop.tool_profile = 'poe2'
    names = [f'poe2.{panel}.{name}' for name in areas]
    scale = 1
    labels = PANELS[panel]

    def layout(pixels, *, language):
        assert pixels.shape == desktop.pixels.shape
        return [(text, Rectangle(left=x*scale+30*(scale-1), top=y*scale, width=w*scale, height=12*scale))
                for text, x, y, w in labels]

    def resize():
        desktop.pixels = np.zeros((455*scale, 810*scale, 3), np.uint8)
        desktop.window['rect'] = rect(-40, 0, 810*scale, 455*scale)

    desktop.extra_backends = {
        'region_ocr_layout': layout,
        # Layout evidence does not certify OCR content from the final crop.
        'region_ocr': lambda pixels, **kw: {'available': True, 'text': '4', 'confidence': .40},
    }

    async def scenario(_observe, call):
        nonlocal scale, labels

        async def read():
            result, _ = await call('read_regions', hwnd=10, control_lease_token=desktop.token,
                                   regions=names, language='ru', include_uncertain_images=False)
            assert result['status'] == 'ok', result
            return result['data']['regions']

        for scale in (1, 2):
            resize()
            for row, (left, top, right, bottom) in zip(await read(), areas.values(), strict=True):
                box = row['region']
                assert row['value'] is None and row['status'] == 'uncertain'
                offset = 30 * (scale-1)
                assert 0 <= left*scale + offset - box['left'] <= 4*scale
                assert 0 <= top*scale - box['top'] <= 4*scale
                assert 0 <= box['left'] + box['width'] - right*scale - offset <= 4*scale
                assert 0 <= box['top'] + box['height'] - bottom*scale <= 4*scale

        labels = labels[1:]  # Other visible text without the current panel heading is not enough.
        for row in await read():
            assert row['status'] == 'not_calibrated' and row['region'] is None
        assert not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize(('panel', 'extra', 'area'), [
    ('character', [('Герой', 505, 20, 54)], 'stats'),
    ('character', [('Дух 20', 290, 250, 65)], 'stats'),
    ('skills', [('Умения', 505, 20, 60)], 'list'),
    ('skills', [('Опция', 280, 160, 45), ('Действие', 280, 260, 55), ('Выбор', 280, 360, 45)], 'list'),
    ('skills', [('I', 260, 63, 9), ('II', 290, 63, 14)], 'weapon_sets'),
    ('skills', [('II', 444, 48, 14)], 'weapon_sets'),
    ('passives', [('7', 572, 22, 12)], 'points'),
])
def test_named_panel_refuses_multiple_plausible_locations(panel, extra, area):
    context = ToolContext(backends={'region_ocr_layout': lambda *_a, **_kw: [
        _label(*label) for label in (*PANELS[panel], *extra)
    ]})
    pixels = np.zeros((455, 810, 3), np.uint8)
    assert vision_calibration.calibrate_named(context, pixels, {f'poe2.{panel}.{area}'}, 'ru') == {}


def test_custom_regions_require_one_current_native_profile():
    desktop = Desktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels[2, 3:5] = ((90, 120, 150), (223, 90, 46))
    desktop.pixels[3, 27:29] = ((175, 45, 210), (24, 210, 70))
    desktop.pixels[8:12, 12:16] = 88
    reads = []

    def ocr(pixels, *, language, kind):
        reads.append((pixels.shape, kind))
        return {'available': True, 'confidence': .99, 'text': str(int(pixels[0, 0, 0]))}

    desktop.extra_backends = {'region_ocr': ocr}

    def landmark(x, y):
        return {'region': rect(x, y, 2, 1),
                'samples': [{'x': i, 'y': 0, 'rgb': desktop.pixels[y, x+i].tolist()} for i in range(2)]}

    identifier = 'poe2.custom.life'
    profile = {'width': 40, 'height': 24, 'dpi': 96, 'landmarks': [landmark(3, 2), landmark(27, 3)],
               'regions': [{'id': identifier, **rect(4, 8), 'kind': 'number'}]}
    alternative = profile | {'dpi': 120, 'regions': [{'id': identifier, **rect(12, 8), 'kind': 'number'}]}
    other_panel = profile | {'landmarks': [landmark(3, 2), landmark(27, 3) | {'region': rect(28, 3, 2, 1)}],
                             'regions': alternative['regions']}

    async def scenario(_observe, call):
        async def read(*profiles):
            result, blocks = await call('read_regions', hwnd=10, control_lease_token=desktop.token,
                                        regions=[identifier], calibrations=list(profiles))
            assert result['status'] == 'ok', result
            assert not any(block.type == 'image' for block in blocks)
            return result['data']['regions'][0]

        def unavailable(row):
            assert row['status'] == 'not_calibrated' and row['value'] is None and row['region'] is None

        row = await read(other_panel, alternative, profile)
        assert row['value'] == 144 and row['region'] == rect(4, 8)
        desktop.dpi = 120
        row = await read(profile, alternative)
        assert row['value'] == 88 and row['region'] == rect(12, 8)
        unavailable(await read(profile))
        unavailable(await read(alternative, alternative | {'dpi': None}))
        desktop.window['rect'] = rect(-40, 0, 39, 24)
        unavailable(await read(alternative))
        # The visible crop is still 40×24, but it's not the complete window.
        desktop.window['rect'] = rect(-41, 0, 41, 24)
        unavailable(await read(alternative))
        desktop.window['rect'] = rect(-40, 0, 40, 24)
        desktop.pixels[3, 27] = 0
        unavailable(await read(alternative))
        assert reads == [((4, 4, 3), 'number'), ((4, 4, 3), 'number')]
        assert not desktop.events

    run(desktop, scenario, 'poe2')


def test_named_crop_is_not_read_if_window_resizes_during_layout_ocr():
    desktop = Desktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels = np.zeros((455, 810, 3), np.uint8)
    desktop.window['rect'] = rect(-40, 0, 810, 455)

    def layout(*_a, **_kw):
        desktop.window['rect']['width'] -= 1
        return [_label(*label) for label in PANELS['character']]

    def unexpected_read(*_a, **_kw):
        pytest.fail('final crop must not be read after a resize during calibration')

    desktop.extra_backends = {'region_ocr_layout': layout, 'region_ocr': unexpected_read}

    async def scenario(_observe, call):
        result, _ = await call('read_regions', hwnd=10, control_lease_token=desktop.token,
                               regions=['poe2.character.stats'], language='ru')
        assert result['error'] == 'window_or_display_changed'
        assert not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize('incomplete', [False, True])
def test_native_layout_maps_overlapping_ocr_tiles_to_the_observed_frame(monkeypatch, incomplete):
    monkeypatch.setattr(vision_calibration, 'sys', SimpleNamespace(platform='win32'))
    pixels = np.zeros((280, 1600, 3), np.uint8)
    pixels[:, 600:, :] = 200  # Marks the origin of the second overlapping tile.

    def worker(gray, russian, *, geometry, timeout):
        # Model WinRT geometries only when the input does not exceed the worker's
        # response budget. The same heading appears in both overlapping crops.
        if gray.shape[1] > 1000:
            return ''
        x = 600 if gray[0, 0] else 0
        if incomplete and not x:
            return ''
        return json.dumps([{'text': text, 'left': left-x, 'top': top, 'right': left-x+width, 'bottom': top+12}
                           for text, left, top, width in (
            ('Пассивные умения', 685, 20, 144), ('Очки пассивных умений: 4', 1070, 25, 160),
        ) if x <= left and left+width <= x+gray.shape[1]])

    monkeypatch.setattr('winact_mcp.core.item_evidence._read_crop', worker)
    name = 'poe2.passives.points'
    result = vision_calibration.calibrate_named(ToolContext(), pixels, {name}, 'ru')
    if incomplete:
        assert result == {}
    else:
        assert result[name] == vision_calibration.NamedRegion(Rectangle(left=1066, top=21, width=168, height=20))


def test_native_rejoins_split_title_and_calibrates_the_visible_russian_points_row(monkeypatch):
    pixels = np.zeros((900, 1400, 3), np.uint8)
    pixels[16:55, 548:853] = (229, 194, 102)
    layout = [
        ('Пассивные', 565, 25, 122), ('ения', 720, 28, 55),
        ('Осталось очков:', 1150, 25, 145), ('Очки восхождения:', 1150, 93, 160),
    ]
    monkeypatch.setattr(vision_calibration, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(vision_calibration, '_native_layout', lambda *_: [_label(*r) for r in layout])

    def read(_context, crop, **_):
        if crop.shape[1] >= 220 and crop[-5, crop.shape[1] // 2, 0] > 200:
            return OCRReading('Пассивные умения', 'Пассивные умения', .85, 'confirmed', 'test')
        return OCRReading(None, None, None, 'uncertain', 'test')

    monkeypatch.setattr(vision_calibration, 'read_crop', read)
    name = 'poe2.passives.points'
    region = vision_calibration.calibrate_named(ToolContext(), pixels, {name}, 'ru')[name]
    assert region.area.left <= 1150 and region.area.left + region.area.width == 1400
    assert region.area.top <= 25 and region.area.top + region.area.height < 93
    value = region.cells['points']
    assert value.left >= 1295 and value.left + value.width == 1400
    assert value.top <= 25 and value.top + value.height < 93


@pytest.mark.parametrize('competing_row', [False, True])
def test_passive_points_isolates_current_right_edge_baseline_even_when_layout_misses_zero(competing_row):
    pixels = np.zeros((1440, 2560, 3), np.uint8)
    layout = [
        ('Пассивные умения', Rectangle(left=1168, top=21, width=245, height=24)),
        ('Осталось очков:', Rectangle(left=2277, top=34, width=181, height=16)),
        ('Очки восхождения:', Rectangle(left=2277, top=88, width=192, height=16)),
    ]
    if competing_row:
        layout.append(('Осталось очков:', Rectangle(left=2290, top=119, width=181, height=16)))
    # Represent the digits the geometry OCR didn't localize and the neighbors
    # it must not include.
    pixels[41:52, 2502:2513] = (255, 255, 255)
    pixels[41:52, 2290:2310] = (225, 0, 0)
    pixels[91:102, 2502:2513] = (0, 0, 225)
    context = ToolContext(backends={'region_ocr_layout': lambda *_a, **_kw: layout})
    name = 'poe2.passives.points'
    regions = vision_calibration.calibrate_named(context, pixels, {name}, 'ru')
    if competing_row:
        assert regions == {}
    else:
        region = regions[name]
        assert region.area.left <= 2277 and region.area.left + region.area.width == 2560
        value = region.cells['points']
        assert 2458 <= value.left <= 2502 and value.left + value.width == 2560
        crop = value.crop(pixels)
        assert np.count_nonzero(crop[:, :, 0]) == 121
        assert np.array_equal(crop[:, :, 0], crop[:, :, 2])


@pytest.mark.parametrize('evidence', ['complete', 'dim_cap', 'unknown', 'conflict'])
def test_character_calibrates_vitals_and_resistance_values_in_separate_columns(evidence):
    panel = [
        ('Герой', 398, 80, 80), ('Сила 50', 77, 220, 70), ('Здоровье', 90, 345, 80),
        ('1448', 115, 378, 35), ('Энерг. щит', 293, 345, 96), ('477', 327, 378, 24),
        ('606', 530, 378, 29), ('100', 728, 378, 31), ('Броня', 208, 489, 48),
        ('Уклонение', 395, 489, 98), ('620/0', 425, 520, 36), ('Сопротивления', 374, 573, 134),
        ('Огонь', 150, 640, 58), ('75 (780/0)', 311, 640, 97), ('Холод', 528, 640, 52),
        ('75/0 (780/0) ;', 687, 640, 98), ('Молния', 150, 719, 58), ('Хаос', 528, 719, 45),
        ('38%', 311, 719, 41), ('1896 (180/0)', 687, 719, 98),
    ]
    if evidence == 'conflict':
        panel.append(('62%', 244, 640, 36))
    pixels = np.zeros((900, 1100, 3), np.uint8)
    for x, y in ((311, 640), (687, 640), (687, 719)):
        # Current glyphs, distinct whitespace, then the parenthesized value.
        # Some cases use identical geometry OCR text but lack physical evidence.
        if evidence == 'unknown' and y == 719:
            continue
        for left, right in ((2, 12), (14, 24), (26, 39), (45, 50), (52, 64), (66, 80), (82, 94)):
            pixels[y+3:y+17, x+left:x+right] = 105 if evidence == 'dim_cap' and left >= 45 else 240
    context = ToolContext(backends={'region_ocr_layout': lambda *_a, **_kw: [
        (text, Rectangle(left=x, top=y, width=w, height=20)) for text, x, y, w in panel]})
    stats, resists = 'poe2.character.stats', 'poe2.character.resistances'
    areas = vision_calibration.calibrate_named(context, pixels, {stats, resists}, 'ru')
    stats_area, resistances = areas[stats].area, areas[resists]
    assert 220 < stats_area.top <= 345
    assert stats_area.top + stats_area.height < 573
    assert stats_area.left + stats_area.width >= 759
    assert resistances.area.top <= 573
    assert resistances.area.left + resistances.area.width >= 785
    expected = {
        'fire': Rectangle(left=306, top=636, width=47, height=28),
        'cold': Rectangle(left=682, top=636, width=47, height=28),
        'lightning': Rectangle(left=311, top=719, width=41, height=20),
        'chaos': Rectangle(left=682, top=715, width=47, height=28),
    }
    if evidence == 'unknown':
        del expected['chaos']
    elif evidence == 'conflict':
        del expected['fire']
    assert resistances.cells == expected


def test_native_skills_recovers_levelled_rows_from_local_ocr_without_inventing_weapon_sets(monkeypatch):
    pixels = np.zeros((900, 1600, 3), np.uint8)
    monkeypatch.setattr(vision_calibration, 'sys', SimpleNamespace(platform='win32'))

    def layout(crop, _):
        if crop.shape == pixels.shape:
            return [_label('Умения', 397, 85, 92), _label('Сила', 240, 163, 64),
                    _label('Наборы оружия', 454, 130, 125)]
        # The second reading is the local, heading-relative crop. Only the
        # names backed by level labels make a repeating card column.
        return [_label(text, x-179, y-73, w) for text, x, y, w in (
            ('Сила (3/10)', 255, 159, 95),
            ('Первое умение', 220, 289, 160), ('Уровень: 17', 444, 289, 98),
            ('Второе умение уровень: 17', 221, 479, 330),
            ('Третье умение', 220, 669, 160), ('Уровень: 17', 444, 669, 98),
        )]

    monkeypatch.setattr(vision_calibration, '_native_layout', layout)
    names = {'poe2.skills.list', 'poe2.skills.weapon_sets'}
    boxes = vision_calibration.calibrate_named(ToolContext(), pixels, names, 'ru')
    assert boxes == {'poe2.skills.list': vision_calibration.NamedRegion(
        Rectangle(left=216, top=285, width=339, height=400))}


@pytest.mark.parametrize('panel', ['character', 'passives'])
@pytest.mark.parametrize('confidence', [.40, .95])
def test_russian_snapshot_heading_requires_confirmed_ocr(monkeypatch, panel, confidence):
    desktop = Wardrobe() if panel == 'character' else GestureDesktop()
    desktop.tool_profile = 'poe2'
    desktop.pixels[5, 3:6] = np.arange(20, 23)[:, None]
    heading = 'Герой' if panel == 'character' else 'Пассивные умения'

    def ocr(_ctx, pixels, **kwargs):
        label = int(pixels[0, 0, 0])
        text = {20: heading, 21: 'allocated', 22: 'general'}.get(label)
        if panel == 'character':
            text = {20: heading, 21: 'I', 22: '62%'}.get(label)
        score = confidence if label == 20 else .95
        return OCRReading(text, text if score >= .8 else None, score,
                          'confirmed' if score >= .8 else 'uncertain', 'test')

    monkeypatch.setattr('winact_mcp.ocr.reading.read_crop', ocr)

    async def scenario(observe, call):
        options = {'frame_id': (await observe())['frame_id'], 'control_lease_token': desktop.token,
                   'guard': GUARD, 'language': 'ru', 'response_mode': 'full'}
        if panel == 'character':
            result, _ = await call('poe2_character_snapshot', **options, layout=_CHAR_LAYOUT,
                                   check_weapon_sets=['I'])
        else:
            layout = {'title': rect(3, 5, 1, 1), 'nodes': [
                {'id': 'a', 'hit': rect(10, 10, 1, 1), 'allocation': rect(4, 5, 1, 1),
                 'tree': rect(5, 5, 1, 1), 'name': rect(5, 16, 1, 1), 'effects': rect(6, 16, 1, 1)},
            ]}
            result, _ = await call('poe2_passive_snapshot', **options, layout=layout)
        if confidence < .8:
            assert result['error'] == f'{panel}_panel_unverified'
            assert not desktop.moves and not desktop.events
        else:
            assert result['status'] == 'ok', result
            if panel == 'character':
                assert result['data']['weapon_sets']['I']['evasion_percent'] == 62
                assert not desktop.events
            else:
                assert result['data']['nodes'][0]['allocated'] is True
                assert not desktop.events

    run(desktop, scenario, 'poe2')
