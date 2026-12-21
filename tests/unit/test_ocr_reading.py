import re

import numpy as np
import pytest

from winact_mcp.core import item_evidence
from winact_mcp.ocr import reading
from winact_mcp.tools.context import ToolContext


@pytest.mark.parametrize(('kind', 'samples', 'expected'), [
    ('number', ('1 448', '1448'), 1448),
    ('fraction', ('1 385 / 1 448', '1385/1448'), {'numerator': 1385, 'denominator': 1448}),
    ('fraction', ('1 38/1448', '138/1448'), None),
    ('fraction', ('477/0', '477/0'), None),
    ('text', ('Умения', 'умения'), 'Умения'),
    ('percent', ('75 %', '75%'), 75),
    ('percent', ('75%', '7596'), None),
    ('percent', ('180/0', '180/0'), None),
    ('percent', ('18%', '19%'), None),
])
@pytest.mark.parametrize("height,width", [(22, 38), (29, 51)])
def test_native_small_crop_needs_two_matching_readable_renderings(monkeypatch, kind, samples, expected, height, width):
    # Native backend contract: simulate recognizer outputs for both source scales.
    pixels = np.full((height, width, 3), 19, dtype=np.uint8)
    pixels[height//3:3*height//4, width//4:3*width//4, 1] = 159
    inputs = []

    def recognize(gray, russian, *, timeout):
        assert russian == (kind != 'percent')
        if len(inputs) < 2:
            assert gray.shape == (2 * (height + 10), 2 * (width + 10))
        inputs.append(gray)
        return samples[len(inputs) - 1] if len(inputs) <= 2 else ''

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    result = reading.read_crop(ctx, pixels, kind=kind, language='en' if kind == 'percent' else 'ru')
    assert not np.array_equal(*inputs[:2])
    assert result.value == expected
    assert result.status == ('uncertain' if expected is None else 'confirmed')


@pytest.fixture
def isolated_glyph():
    pixels = np.full((29, 32, 3), 16, dtype=np.uint8)
    y, x = np.ogrid[:29, :32]
    radius = ((y - 14) / 8.5) ** 2 + ((x - 21) / 4.5) ** 2
    pixels[(.42 <= radius) & (radius <= 1)] = 190
    return pixels


@pytest.mark.parametrize(('samples', 'expected'), [
    (('0', '0'), 0),
    (('7', '7'), 7),
    (('0', ''), None),
    (('0', 'O'), None),
    (('О', '0'), None),
    (('0', '8'), None),
    (('10', '10'), None),
    (('', ''), None),
])
@pytest.mark.parametrize('dark_ink', [False, True])
def test_native_isolated_number_needs_literal_agreement(monkeypatch, isolated_glyph, samples, expected, dark_ink):
    rasters = []

    def recognize(gray, _russian, *, timeout):
        rasters.append(gray)
        if len(rasters) <= 2:
            return ''  # WinRT misses the isolated glyph in both ordinary renderings.
        return samples[len(rasters) - 3]

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    result = reading.read_crop(ctx, 255 - isolated_glyph if dark_ink else isolated_glyph,
                               language='en', kind='number')

    assert result.value == expected
    assert result.status == ('uncertain' if expected is None else 'confirmed')
    if expected is not None:
        for raster in rasters[2:]:
            ys, xs = np.nonzero(raster >= 128)
            assert np.ptp(ys) >= 30
            assert abs(xs.min() + xs.max() - (raster.shape[1] - 1)) <= 2
            assert ys.min() >= 10 and raster.shape[0] - 1 - ys.max() >= 10
        assert not np.array_equal(*rasters[2:])


def test_native_isolated_number_vetoes_letter_from_other_language(monkeypatch, isolated_glyph):
    english = iter(('', '', '0', '0'))

    def recognize(_gray, russian, *, timeout):
        return 'О' if russian else next(english)

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    result = reading.read_crop(ctx, isolated_glyph, kind='number')

    assert result.text == '0'
    assert result.value is None
    assert result.status == 'uncertain'


@pytest.mark.parametrize(('readings', 'expected'), [
    (('Value: 0 units', 'Value 0 end'), 0),
    (('Value: O units', 'Value 0 end'), None),
    (('Value: 0 units', 'Value 8 end'), None),
    (('Value: 0 units', '0'), None),
])
def test_native_numeric_context_needs_both_literal_glyphs_and_expected_anchors(
        monkeypatch, isolated_glyph, readings, expected):
    contexts = [(np.zeros((20, 101), np.uint8), re.compile(r'Value: ([0-9]) units')),
                (np.zeros((20, 102), np.uint8), re.compile(r'Value ([0-9]) end'))]
    monkeypatch.setattr(reading, '_glyph_contexts', lambda _: contexts)
    monkeypatch.setattr(item_evidence, '_read_crop',
                        lambda gray, *_a, **_kw: readings[gray.shape[1] - 101] if gray.shape[1] in (101, 102) else '')
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    assert reading.read_crop(ctx, isolated_glyph, kind='number', language='ru').value == expected


def test_native_isolated_number_stays_unknown_when_ocr_fails(monkeypatch, isolated_glyph):
    responses = iter(('', '', '0'))

    def recognize(*_args, **_kwargs):
        response = next(responses, None)
        if response is None:
            raise OSError('OCR process unavailable')
        return response

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    result = reading.read_crop(ctx, isolated_glyph, language='en', kind='number')

    assert result.value is None
    assert result.status == 'unavailable'


def test_native_tooltip_does_not_confirm_a_moved_name_property_boundary(monkeypatch):
    responses = iter(('Кольцо\nЗащита +5', 'Кольцо Защита\n+5'))
    monkeypatch.setattr(item_evidence, '_read_crop', lambda *a, **kw: next(responses))
    pixels = np.zeros((80, 130, 3), dtype=np.uint8)
    pixels[10:40, 5:40] = 140

    assert reading._native(pixels, 'ru', 'text', None, preserve_lines=True)['confidence'] < .8


@pytest.mark.parametrize(('russian', 'confirmed'), [('7596', True), ('76%', False)])
def test_native_russian_percent_requires_literals_and_vetoes_conflicts(monkeypatch, russian, confirmed):
    # Russian OCR can read the strokes of '%' as digits. Recover only if a
    # second recognizer reads the literal sign twice, not by rewriting digits.
    def recognize(gray, ru, *, timeout):
        if ru:
            return russian
        return '75%' if gray.shape[0] > 80 else next(english)

    english = iter(('7596', '75%'))
    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    pixels = np.zeros((29, 51, 3), dtype=np.uint8)
    pixels[8:20, 5:40] = 140

    result = reading._native(pixels, 'ru', 'percent', None)
    assert result['text'] == '75%'
    assert (result['confidence'] >= .8) is confirmed


@pytest.mark.parametrize(('symbol', 'expected'), [('percent', 18), ('literal_0/0', None), ('plain', None)])
def test_percent_fallback_proves_unit_from_pixels_without_rewriting_ocr(monkeypatch, symbol, expected):
    pixels = np.full((25, 60, 3), 30, dtype=np.uint8)
    pixels[3:17, 8:11] = 200
    pixels[3:17, 15:23] = 200

    def loop(y, x, h, w):
        pixels[y:y+h, x:x+w] = 200
        pixels[y+1:y+h-1, x+1:x+w-1] = 30

    if symbol == 'percent':
        for y in range(3, 17):
            pixels[y, 31 + (16-y)*2//3] = 200
        loop(3, 30, 5, 5)
        loop(12, 38, 5, 5)
    elif symbol == 'literal_0/0':
        loop(3, 30, 14, 5)
        for y in range(3, 17):
            pixels[y, 37 + (16-y)//3] = 200
        loop(3, 45, 14, 5)

    monkeypatch.setattr(item_evidence, '_read_crop', lambda gray, *a, **kw: '18' if gray.shape[1] < 100 else '180/0')
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    assert reading.read_crop(ctx, pixels, kind='percent', language='ru').value == expected


@pytest.mark.parametrize(('alternate', 'confirmed'), [('Герой', True), ('Терой', False)])
def test_native_corroborates_dark_heading_ink_without_lowering_threshold(monkeypatch, alternate, confirmed):
    pixels = np.full((30, 100, 3), (235, 190, 102), dtype=np.uint8)
    pixels[8:24, 24:74] = (25, 14, 6)
    calls = []

    def recognize(gray, *_a, **_kw):
        if not calls:
            assert gray[27, 75] < gray[27, 36]
        else:
            assert gray[27, 75] > gray[27, 36]
        calls.append(gray)
        return 'Герой' if len(calls) == 1 else alternate

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    native = reading._native(pixels, 'ru', 'text', None)
    assert (native['confidence'] >= .8) is confirmed


def test_native_text_does_not_count_identical_large_rasters_twice(monkeypatch):
    monkeypatch.setattr(item_evidence, '_read_crop', lambda *a, **kw: 'Герой')
    pixels = np.zeros((29, 1320, 3), dtype=np.uint8)
    pixels[5:20, 20:90] = 255
    assert reading._native(pixels, 'ru', 'text', None)['confidence'] < .8
