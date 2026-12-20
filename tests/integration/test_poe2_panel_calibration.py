"""Current-frame named regions and Russian titles through the PoE 2 tools."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import GUARD, Desktop, rect, run
from tests.integration.test_poe2_snapshots import Wardrobe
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
        assert result[name] == Rectangle(left=1066, top=21, width=168, height=20)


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
            title = rect(3, 1, 1, 1)
            layout = {'title': title, 'fields': {'active_weapon_set': rect(4, 1, 1, 1),
                                                'evasion_percent': rect(5, 1, 1, 1)}}
            result, _ = await call('poe2_character_snapshot', **options, layout=layout,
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
